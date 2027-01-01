/** What the relay agent's turn check is told about the voice model's own tool calls: which tools answer a turn
 *  outright, and which act on this computer and report how it went. Dependency-free, so testable without the voice runtime. */

/** Inline tools that act on this computer. Each does one part of a request, so the turn is still checked for
 *  the rest. Looking (describe_screen) is not one: what was seen may still need the core. */
export const SCREEN_ACTION_TOOLS: readonly string[] = [
	'switch_app', 'open_url', 'open_file', 'switch_tab', 'close_tab',
	'type_text', 'press_key', 'scroll', 'click', 'click_control',
];

/** The skills' answering tools and cancel_task. A status call stays out: a request the voice model routed to
 *  get_task_status still reaches the turn check. */
export function answeringToolNames(fromSkills: readonly string[]): Set<string> {
	return new Set([...fromSkills, 'cancel_task']);
}

/** One action the voice model took on this computer, and what its tool answered. */
export interface InlineAction {
	name: string;
	args: string;
	/** A status word that means it worked, `failed: <class>`, `not done: <word>` or `left to the user: <word>`. */
	outcome: string;
}

const clip = (s: string, max: number) => { const t = s.replace(/\s+/g, ' ').trim(); return t.length > max ? `${t.slice(0, max)}…` : t; };

/** How an argument is told: as it is, as a key name, as its length, as a URL without its query, or as a file name. */
type Shown = 'value' | 'key' | 'length' | 'url' | 'file';

/** The only argument values the turn check is told; any other field is named without its value. */
const SHOWN_ARGS: Readonly<Record<string, Readonly<Record<string, Shown>>>> = {
	switch_app: { app: 'value' },
	open_url: { url: 'url' },
	open_file: { path: 'file', app: 'value', fullscreen: 'value' },
	switch_tab: { keyword: 'value' },
	type_text: { text: 'length', mode: 'value', append: 'value' },
	press_key: { key: 'key', modifiers: 'value', app: 'value' },
	scroll: { direction: 'value', amount: 'value', target: 'value' },
	click: { x: 'value', y: 'value', shortcut: 'key' },
	click_control: { name: 'value' },
};

const KEY_NAME = /^(.|enter|return|escape|esc|tab|delete|backspace|space|home|end|pageup|pagedown|f\d\d?|(up|down|left|right)(arrow)?|arrow(up|down|left|right)|command|cmd|shift|control|ctrl|option|alt)$/i;

/** Scheme, host and path: no query, fragment or user name. A scheme without a host is told alone. */
function bareUrl(raw: string): string {
	const text = raw.trim();
	const full = /^[a-z][\w+.-]*:\/\//i.test(text);
	const other = full ? null : /^[a-z][\w+.-]*:(?!\d)/i.exec(text);
	if (other) return other[0];
	try {
		const u = new URL(full ? text : `https://${text}`);
		return `${full ? `${u.protocol}//` : ''}${u.host}${u.pathname}`;
	} catch { return 'unreadable address'; }
}

function shownValue(how: Shown | undefined, value: unknown): unknown {
	const size = (s: string) => `${[...s].length} chars`;
	if (typeof value === 'boolean' || typeof value === 'number') return how && how !== 'length' ? value : '(not shown)';
	if (Array.isArray(value)) return value.map((v) => shownValue(how, v));
	if (!how || typeof value !== 'string') return '(not shown)';
	if (how === 'length') return size(value);
	if (how === 'key') return value.split('+').every((k) => KEY_NAME.test(k.trim())) ? value : size(value);
	if (how === 'url') return clip(bareUrl(value), 120);
	return clip(how === 'file' ? value.split(/[/\\]/).filter(Boolean).pop() ?? '' : value, 80);
}

/** A tool call's arguments as the turn check may read them. `fields`: a skill's own safe fields for the tool. */
export function actionArgs(name: string, args: unknown, fields: readonly string[] = []): string {
	const shown: Record<string, Shown> = { ...Object.fromEntries(fields.map((f) => [f, 'value' as const])), ...SHOWN_ARGS[name] };
	const given = args && typeof args === 'object' ? Object.entries(args) : [];
	return clip(JSON.stringify(Object.fromEntries(given.map(([k, v]) => [k, shownValue(shown[k], v)]))), 200);
}

/** An error's text can echo the arguments, so only its class is told. */
const ERROR_CLASSES: ReadonlyArray<readonly [RegExp, string]> = [
	[/permission|not allowed|not authori[sz]ed|assistive|accessibility|-1743|-1719|\(1002\)/i, 'permission needed'],
	[/could not switch/i, 'app switch failed'],
	[/timed? ?out|ETIMEDOUT/i, 'timed out'],
	[/not (found|installed|exist)|no such|no .{0,60}(found|matching)|can[’']t get|-1728/i, 'not found'],
	[/unsupported|invalid|provide|empty|whitespace|zero-width|unresolved/i, 'invalid input'],
];
const errorClass = (text: string) => ERROR_CLASSES.find(([pattern]) => pattern.test(text.replace(/\s+/g, ' ')))?.[1] ?? 'error';

/** The status words with which a screen action says it did its part. Any other word, or none, is not done. */
export const WORKED_STATUSES: ReadonlySet<string> = new Set([
	'switched', 'opened', 'reused', 'closed', 'typed', 'pressed', 'clicked', 'scrolled', 'focused', 'selected', 'raised', 'ok',
]);

/** An action still running when the turn check stops waiting for it. It may yet be done, so it is final for the check: never work for the core. */
export const STILL_RUNNING = 'left to the user: still running';

/** A tool result in one line. Whether it worked is decided here, from the closed list, never by the reader of the word. */
export function actionOutcome(result: unknown): string {
	const r = (result && typeof result === 'object' ? result : {}) as { error?: unknown; status?: unknown };
	if (r.error) return `failed: ${errorClass(String(r.error))}`;
	const word = typeof r.status === 'string' ? clip(r.status, 60) : '';
	// Only the user may press it: final, and never work for the core.
	if (word === 'user_must_press') return `left to the user: ${word}`;
	if (WORKED_STATUSES.has(word)) return word;
	return `not done: ${word || 'finished, result unknown'}`;
}

/** Told of an action the moment it starts; `outcome` settles with how it went and never rejects. */
export type ReportAction = (name: string, args: string, outcome: Promise<string>) => void;

/** Wraps the named tools so each run is reported. The others pass through. */
export function reportActions<T extends { name: string; execute: (...a: never[]) => Promise<unknown> }>(
	tools: readonly T[], names: ReadonlySet<string>, report: ReportAction, fields: Readonly<Record<string, readonly string[]>> = {},
): T[] {
	return tools.map((tool) => {
		if (!names.has(tool.name)) return tool;
		const execute = (...a: Parameters<T['execute']>) => {
			const run = Promise.resolve().then(() => tool.execute(...a));
			report(tool.name, actionArgs(tool.name, a[0], fields[tool.name]), run.then(actionOutcome, (err) => actionOutcome({ error: err instanceof Error ? err.message : err })));
			return run;
		};
		return { ...tool, execute } as T;
	});
}
