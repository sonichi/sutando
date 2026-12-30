/**
 * Tools that must not run while a goodbye closes the session: they act towards other people, on the
 * computer in front of the person, or delete. A tool says so itself with `outward: true`; every other
 * tool keeps working, so "Goodbye. Oh, and add milk to my list" is still served.
 */
import type { ToolDefinition } from 'bodhi-realtime-agent';

/** A tool definition that may declare itself outward (the model provider is never sent the flag). */
export type OutwardTool = ToolDefinition & { outward?: true };

export const CLOSING_REFUSAL = {
	error: 'session_closing',
	message: 'Nothing was done: the person has said goodbye and this conversation is closing. Tell them in one short sentence that it was not done and that they can ask again when they come back. Do not ask a question and do not try another tool for it.',
};

/** The same tools, with an outward one answering CLOSING_REFUSAL while `closing()` is true. */
export function refuseOutwardWhileClosing<T extends { outward?: boolean; execute: (...a: never[]) => unknown }>(tools: readonly T[], closing: () => boolean): T[] {
	return tools.map((t) => !t.outward ? t : { ...t, execute: (...a: Parameters<T['execute']>) => (closing() ? CLOSING_REFUSAL : t.execute(...a)) });
}
