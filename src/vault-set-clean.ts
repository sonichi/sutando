/**
 * Removes a `vault set KEY VALUE` from a text before it is written, logged or kept: src/vault_turns.py,
 * called rather than copied. Only a text that names the command pays for the call; when it
 * cannot be made, the whole text is withheld.
 */
import { execFile, execFileSync } from 'node:child_process';
import { createHmac, randomBytes } from 'node:crypto';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { requirePython } from './python-binary.js';
import { findRepoRoot } from './sutando_config.js';

/** Never narrower than the grammar, which reads what this finds. */
const COMMAND = /vault[^a-z0-9]*set(?![a-z0-9])/i;
const decoded = (text: string) => text.replace(/(?:%[0-9a-f]{2})+/gi, (codes) => Buffer.from(codes.replaceAll('%', ''), 'hex').toString());
/** An address is read without its encoding too, that of an address inside another one included. */
const NAMES_IT = { test(text: string): boolean {
	let seen = text;
	for (let round = 0; round < 6; round++) {
		if (COMMAND.test(seen)) return true;
		if (!seen.includes('%')) return false;
		const next = plain(decoded(seen));
		if (next === seen) return false;
		seen = next;
	}
	return false;
} };
/** One character at a time, as the grammar does: over the whole text a mark would join a letter or split off one. */
const plain = (text: string) => Array.from(text, (c) => {
	const one = c.normalize('NFKC');
	return [...one].length === 1 ? one : c;
}).join('');
const WITHHELD = '[vault: this text named the vault command and could not be cleaned, so it was withheld]';
const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(findRepoRoot(HERE) ?? join(HERE, '..'), 'src');

export type Cleaner = (text: string) => string;
/** src/vault_turns.py's answer; `open`: a name or value may still follow; `waiting`: a later turn may still be withheld;
 *  `removed`: words to look for in later turns, and whether in the user's too. */
export type CleanedTurns = { texts: string[]; withheld: boolean[]; open: boolean; waiting: boolean; removed?: Array<[words: string, everyone: boolean]> };
export type TurnsCleaner = (turns: Array<[role: string, text: string]>) => CleanedTurns;

/** How long a cleaner that hangs may hold up the voice loop, once, and how long until it is tried again beside it:
 *  twice as long after each hang in the same call, `mostMs` at most. */
export const PATIENCE = { lookMs: 5_000, againMs: 30_000, mostMs: 240_000 };
/** `now`: nothing is asked. `times`: hangs in this call. */
export const hanging = { now: false, times: 0 };
const tryAgain = () => {
	const pause = Math.min(PATIENCE.againMs * 2 ** hanging.times++, PATIENCE.mostMs);
	setTimeout(() => {
		try {
			const probe = execFile(requirePython(), [join(SRC, 'vault_turns.py')], { timeout: PATIENCE.lookMs, killSignal: 'SIGKILL' },
				(failed) => { if (failed) tryAgain(); else hanging.now = false; });
			probe.stdin?.on('error', () => {}).end('[]');
		} catch { tryAgain(); }
	}, pause).unref();
};
const run = (args: string[], input: string) => {
	if (hanging.now) throw new Error('the cleaner hangs');
	try {
		return execFileSync(requirePython(), [join(SRC, args[0]), ...args.slice(1)], {
			input, encoding: 'utf8', timeout: PATIENCE.lookMs, killSignal: 'SIGKILL', maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
		});
	} catch (e) {
		if ((e as { code?: string }).code === 'ETIMEDOUT') { hanging.now = true; tryAgain(); }
		throw e;
	}
};
const runCleaner: Cleaner = (text) => {
	const done = JSON.parse(run(['vault_turns.py', 'text'], text)) as { text: string; removed: Array<[string, boolean]> };
	done.removed.forEach(([words, everyone]) => remember(words, everyone));
	return done.text;
};
const runTurns: TurnsCleaner = (turns) => JSON.parse(run(['vault_turns.py'], JSON.stringify(turns)));
const ASCII = /^[\x00-\x7f]*$/;
/** The two looks before `plain` are native and never narrower: it is the slow part, and runs on the voice loop. */
const namesIt = (text: string) => ASCII.test(text) ? NAMES_IT.test(text) : (text.includes('%') || /vault/i.test(text.normalize('NFKD'))) && NAMES_IT.test(plain(text));

const REMOVED = '[vault: removed, it was given for the vault before]';
/** What was removed, only as keyed hashes by length, for this process and until forgetRemoved: true, for everyone's words. */
const removed = new Map<number, Map<string, boolean>>();
const MOST_REMOVED = 200;
const KEY = randomBytes(32);
const mark = (said: string) => createHmac('sha256', KEY).update(said).digest('base64');
/** A digit said as a word counts as the digit, a sign said as a word as nothing: _DIGIT_OF and _SAID_AS_NOTHING of vault_turns.py. */
const READ_OUT = new Map<string, string>([...'zero one two three four five six seven eight nine'.split(' ').entries(), ...[...'零一二三四五六七八九'].entries()]
	.map(([n, word]) => [word, String(n)] as [string, string])
	.concat([['〇', '0'], ['幺', '1'], ['两', '2'], ['兩', '2']], ['underscore', 'dash', 'hyphen', 'dot', 'slash', 'minus', 'capital'].map((sign) => [sign, ''])));
/** A run of letters and digits, or one Chinese, Japanese or Korean character, which have no spaces. */
const PIECES = /(?=[\p{L}\p{N}])[\u3001-\u30ff\u3400-\u9fff\uac00-\ud7a3]|(?:(?![\u3001-\u30ff\u3400-\u9fff\uac00-\ud7a3])[\p{L}\p{N}])+/gu;
const pieces = (text: string) => [...text.matchAll(PIECES)].map((m) => {
	const said = plain(m[0]).toLowerCase();
	return { from: m.index, to: m.index + m[0].length, said: READ_OUT.get(said) ?? said };
});
/** Four or five digits are found only when they stand together, one by one, or all apart by one space or dash: 12:24 is a time. */
const apart = (said: string, parts: number, between: Set<string>) => said.length < 6 && /^\d+$/.test(said) && parts < said.length && (between.size > 1 || !/^[ -]?$/.test([...between][0] ?? ''));
function remember(words: string, everyone: boolean): void {
	const said = pieces(plain(words)).map((p) => p.said).join('');
	if (!said) return;
	const same = removed.get(said.length) ?? new Map<string, boolean>();
	const id = mark(said);
	same.set(id, everyone || !!same.get(id));
	removed.set(said.length, same);
	if (same.size > MOST_REMOVED) same.delete(same.keys().next().value!);
}
/** `text` without what was removed before, however it is spaced, spelled out or capitalised here. */
function withoutRemoved(text: string, theirs: boolean): string {
	if (!removed.size) return text;
	const longest = Math.max(...removed.keys());
	const all = pieces(text);
	let out = '';
	let done = 0;
	for (let n = 0; n < all.length; n++) {
		let said = '';
		let end = -1;
		let last = n;
		let parts = 0;
		const between = new Set<string>();
		for (let k = n; k < all.length && said.length < longest; k++) {
			if (!all[k].said) { if (k === n) break; continue; }
			if (k > n) between.add(text.slice(all[last].to, all[k].from));
			last = k;
			parts++;
			said += all[k].said;
			const everyone = removed.get(said.length)?.get(mark(said));
			if ((everyone || (everyone === false && !theirs)) && !apart(said, parts, between)) end = k;
		}
		if (end < 0) continue;
		out += text.slice(done, all[n].from) + REMOVED;
		done = all[end].to;
		n = end;
	}
	return out + text.slice(done);
}
/** The call is over: nothing is looked for any more, unless the next one goes on with `conversation` and the command. */
export function forgetRemoved({ items, summary }: Conversation = { items: [] }): void {
	if (!summary && !items.some((i) => typeof i?.content === 'string' && namesIt(i.content))) removed.clear();
}

/** A text that speaks of such a value: words that may only have been a request are looked for in it too. */
const OF_A_SECRET = /(?<![a-z])(?:vaults?|(?<!\d ?)volt|passwords?|passcodes?|passphrases?|pins?|secrets?|tokens?|credentials?|keys?|codes?(?! ?(?:in|of|for|review|base|change)))(?![a-z])|密码|密碼|口令|密钥|密鑰|パスワード|暗証番号|비밀번호|암호/i;

export function cleanVaultSet(text: string, clean: Cleaner = runCleaner): string {
	const theirs = !OF_A_SECRET.test(text);
	if (!namesIt(text)) return withoutRemoved(text, theirs);
	try {
		return withoutRemoved(clean(text), theirs);
	} catch {
		return WITHHELD;
	}
}

/** User items that are the runtime's own markers, not the owner's words. */
export const NOT_OWNER_WORDS = ['[System:', '[Uploaded file:'];
/** Without the cleaner the summary waits for this many of the user's turns after the command, no longer. */
const LONGEST_WAIT = 12;
type Turn = { role: string; content?: string | null };
/** Turns withheld once stay so, also when the turn with the command has left the live conversation. */
const withheldTurns = new WeakMap<object, string>();
/** Turns that came while the cleaner could not run, with the command before them: hidden until it runs again,
 *  the command's own note says its wait may go on. A conversation gets one when a summary has dropped the command. */
const undecided = new WeakMap<object, Turn>();
/** For a conversation whose summary dropped a command while a later turn may still be withheld: the turns since it,
 *  and the user's turn with which the wait was over: only once the user says another is that one heard to its end. */
const droppedTurns = new WeakMap<object, { turns: ReadonlyArray<Turn>; overAt?: Turn }>();

/** A call's turns, each cleaned on its own, in one run and only when one names the command. A turn may hold the value
 *  of an earlier one: give every turn there is, cut afterwards, and name the live `conversation` they are from. */
export function cleanVaultTurns(
	items: ReadonlyArray<Turn>, clean: TurnsCleaner = runTurns, conversation: ReadonlyArray<Turn> = items,
): { texts: string[]; open: boolean; waiting: boolean; ran: boolean } {
	const said = items.map((i) => (typeof i?.content === 'string' ? i.content : ''));
	const theirs = items.map((i, n) => i?.role === 'user' && !NOT_OWNER_WORDS.some((m) => said[n].trimStart().startsWith(m)));
	const since = droppedTurns.get(conversation);
	if (since) {
		const done = cleanVaultTurns([...since.turns, ...items], clean);
		const last = items[theirs.lastIndexOf(true)];
		if (done.waiting) since.overAt = undefined;
		else if (last && items.every((i) => conversation.includes(i))) {
			since.overAt ??= last;
			if (conversation.indexOf(last) > conversation.indexOf(since.overAt)) droppedTurns.delete(conversation);
		}
		return { ...done, texts: done.texts.slice(since.turns.length) };
	}
	const first = said.findIndex(namesIt);
	const cut = undecided.has(conversation) ? 0 : items.findIndex((i) => i && undecided.has(i));
	const command = undecided.get(conversation) ?? undecided.get(items[cut] ?? items);
	if (items.length && command && undecided.has(command) && (first < 0 || cut < first)) {
		const held = items.filter((i, n) => theirs[n] && undecided.has(i));
		const done = cleanVaultTurns([...items.slice(0, cut), command, ...items.slice(cut)], clean);
		// The turns between are gone, so what was hidden here stays so for good.
		if (done.ran) held.forEach((i) => { if (!withheldTurns.has(i)) withheldTurns.set(i, WITHHELD); });
		return { ...done, open: done.ran && done.open, texts: items.map((i, n) => (i && withheldTurns.get(i)) ?? done.texts[n < cut ? n : n + 1]) };
	}
	let texts = said;
	let open = false;
	let waiting = false;
	let ran = true;
	if (first >= 0) {
		const last = said.findLastIndex(namesIt);
		try {
			const done = clean(said.map((text, n) => [theirs[n] ? 'user' : 'other', text]));
			if (done.texts.length !== said.length || !done.texts.every((t) => typeof t === 'string')) throw new Error('unusable');
			({ texts, open, waiting } = done);
			done.removed?.forEach(([words, everyone]) => remember(words, everyone));
			const wasUndecided = undecided.has(items[last]);
			items.forEach((i, n) => { if (i && n >= first) undecided.delete(i); });
			if (wasUndecided && waiting) undecided.set(items[last], items[last]);
			done.withheld.forEach((hidden, n) => { if (hidden) withheldTurns.set(items[n], texts[n]); });
		} catch {
			// Which turn holds a value cannot be told: every user's turn from the first command on.
			texts = said.map((text, n) => (n >= first && (theirs[n] || namesIt(text)) ? WITHHELD : text));
			items.forEach((i, n) => { if (i && n >= first) undecided.set(i, items[last]); });
			// Only the summary goes on after a while: it is given the hidden texts, and may then drop the command.
			open = theirs.filter((user, n) => user && n > last).length < LONGEST_WAIT;
			waiting = true;
			ran = false;
		}
	}
	return { texts: texts.map((text, n) => withheldTurns.get(items[n]) ?? (theirs[n] && undecided.has(items[n]) ? WITHHELD : withoutRemoved(text, theirs[n]))), open, waiting, ran };
}

/** `left` is what a summary left of the conversation `was`, whose turns were `all`; `waiting` as cleanVaultTurns said. */
export function summaryLeft(left: ReadonlyArray<Turn>, was: ReadonlyArray<Turn>, all: ReadonlyArray<Turn>, waiting: boolean): void {
	const last = all.findLast((i) => i && undecided.has(i));
	if (last && !left.includes(undecided.get(last)!)) undecided.set(left, undecided.get(last)!);
	if (last || !waiting) return;
	const turns = [...(droppedTurns.get(was)?.turns ?? []), ...all].filter((i) => !left.includes(i));
	const command = turns.findLastIndex((i) => typeof i?.content === 'string' && namesIt(i.content));
	if (command >= 0) droppedTurns.set(left, { turns: turns.slice(command) });
}

/** Turns kept at most while a value is waited for, and the command among them, should the wait not end. */
const MOST_KEPT = 200;

export type Conversation = { readonly items: ReadonlyArray<Turn>; readonly summary?: string | null };
/** Given each new turn of a call once, in order, it answers their texts. */
export interface TurnCleaner {
	(items: ReadonlyArray<Turn>): string[];
	/** The call is over: start anew, unless the next one goes on with a conversation in which a value may follow. */
	callOver(conversation: Conversation): void;
}

/** Cleans a call's turns as they come. The turns before one are remembered while a value may still come, also
 *  when the live conversation is cleared or reset. */
export function turnCleaner(clean?: TurnsCleaner): TurnCleaner {
	let before: Turn[] = [];
	const next = (items: ReadonlyArray<Turn>) => {
		if (!items.length) return [];
		// The usual turn: nothing is waited for and nothing names the command.
		if (!before.length && !items.some((i) => typeof i?.content === 'string' && namesIt(i.content)))
			return items.map((i) => (typeof i?.content === 'string' ? withheldTurns.get(i) ?? withoutRemoved(i.content, i.role === 'user') : ''));
		const said = [...before, ...items];
		const { texts, waiting } = cleanVaultTurns(said, clean);
		before = waiting ? said.slice(-MOST_KEPT) : [];
		const command = said.slice(0, said.length - before.length).reverse().find((i) => typeof i?.content === 'string' && namesIt(i.content));
		if (waiting && command && !before.some((i) => typeof i?.content === 'string' && namesIt(i.content))) before[0] = command;
		return texts.slice(said.length - items.length);
	};
	return Object.assign(next, { callOver: ({ items, summary }: Conversation) => {
		hanging.times = 0;
		if (!summary && !items.some((i) => before.includes(i) || (typeof i?.content === 'string' && namesIt(i.content)))) before = [];
	} });
}
