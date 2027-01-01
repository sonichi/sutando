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
	/** A status word that means it worked, `failed: <why>`, or `not done: <word>`. */
	outcome: string;
}

const clip = (s: string, max: number) => { const t = s.replace(/\s+/g, ' ').trim(); return t.length > max ? `${t.slice(0, max)}…` : t; };

/** The status words with which a screen action says it did its part. Any other word, or none, is not done. */
export const WORKED_STATUSES: ReadonlySet<string> = new Set([
	'switched', 'opened', 'reused', 'closed', 'typed', 'pressed', 'clicked', 'scrolled', 'focused', 'selected', 'raised', 'ok',
]);

/** An action still running when the turn check stops waiting for it. */
export const STILL_RUNNING = 'not done: still running';

/** A tool result in one line. Whether it worked is decided here, from the closed list, never by the reader of the word. */
export function actionOutcome(result: unknown): string {
	const r = (result && typeof result === 'object' ? result : {}) as { error?: unknown; status?: unknown };
	if (r.error) return `failed: ${clip(String(r.error), 160)}`;
	const word = typeof r.status === 'string' ? clip(r.status, 60) : '';
	if (WORKED_STATUSES.has(word)) return word;
	return `not done: ${word || 'finished, result unknown'}`;
}

/** Told of an action the moment it starts; `outcome` settles with how it went and never rejects. */
export type ReportAction = (name: string, args: string, outcome: Promise<string>) => void;

/** Wraps the named tools so each run is reported. The others pass through. */
export function reportActions<T extends { name: string; execute: (...a: never[]) => Promise<unknown> }>(
	tools: readonly T[], names: ReadonlySet<string>, report: ReportAction,
): T[] {
	return tools.map((tool) => {
		if (!names.has(tool.name)) return tool;
		const execute = (...a: Parameters<T['execute']>) => {
			const run = Promise.resolve().then(() => tool.execute(...a));
			report(tool.name, clip(JSON.stringify(a[0] ?? {}), 200), run.then(actionOutcome, (err) => actionOutcome({ error: err instanceof Error ? err.message : err })));
			return run;
		};
		return { ...tool, execute } as T;
	});
}
