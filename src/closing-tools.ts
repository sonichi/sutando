/**
 * Tools that must not run while a goodbye closes the session: they act towards other people, on the
 * computer in front of the person, start a recording or the camera, or delete. A tool says so itself
 * with `outward` (true, or a function of the call's arguments so that a stop still works); every other
 * tool keeps working, so "Goodbye. Oh, and add milk to my list" is still served.
 */
import type { ToolDefinition } from 'bodhi-realtime-agent';

/** A tool definition that may declare itself outward (the model provider is never sent the flag). */
export type OutwardTool = ToolDefinition & { outward?: true | ((args: Record<string, unknown>) => boolean) };

export const CLOSING_REFUSAL = {
	error: 'session_closing',
	message: 'Nothing was done: the person has said goodbye and this conversation is closing. Tell them in one short sentence that it was not done and that they can ask again when they come back. Do not ask a question and do not try another tool for it.',
};

/** On a task handed to the core after the goodbye: the person has left, so nobody can correct a call or a message. */
export const AFTER_GOODBYE_RULE = 'Ask first, and wait for a new yes, before anything that reaches other people, costs money, records, or cannot be undone. The request itself is not that yes. For the rest, your usual rules apply.';
export const AFTER_GOODBYE_NOTE = `Said after a goodbye, while the conversation was closing. ${AFTER_GOODBYE_RULE}`;

/** In the end-of-call task, once, when it holds lines said after the goodbye (they are marked as such). */
export const AFTER_GOODBYE_LINES_TAG = 'said after the goodbye';
export const AFTER_GOODBYE_LINES_NOTE = `Lines marked "(${AFTER_GOODBYE_LINES_TAG})" were said while the conversation was closing. ${AFTER_GOODBYE_RULE} A request among them that the voice agent refused, or handed over to you as a task of its own, is not to be done again from this task.`;

/** The same hand-over, said once the person has come back: the conversation is no longer closing. */
export const AFTER_GOODBYE_HANDED_OVER_BACK = 'Their last request, said as they were leaving, was handed over to the core, not carried out. Tell them in one short sentence that it is handed over; if it would contact somebody, say as well that nobody is contacted before the person you are talking to has said yes; never say that the other person is asked. Never say that you are calling, sending or doing it now. Do not ask a question and do not call work again.';

/** What the voice model is told once such a task is with the core. */
export const AFTER_GOODBYE_HANDED_OVER = 'The person has said goodbye and this conversation is closing. Their last request was handed over to the core, not carried out. Tell them in one short sentence that it is handed over; if it would contact somebody, say as well that nobody is contacted before the person you are talking to has said yes; never say that the other person is asked. Never say that you are calling, sending or doing it now. Do not ask a question and do not call work again.';

/** The same tools, with an outward call answering CLOSING_REFUSAL (and telling `onRefused`) while `closing()` is true. */
export function refuseOutwardWhileClosing<T extends { outward?: unknown; execute: (...a: never[]) => unknown }>(tools: readonly T[], closing: () => boolean, onRefused: () => void = () => {}): T[] {
	return tools.map((t) => !t.outward ? t : {
		...t,
		// The voice library calls `.then` on what a tool returns, so the refusal has to be a promise too.
		execute: async (...a: Parameters<T['execute']>) => {
			const outward = t.outward === true || (typeof t.outward === 'function' && t.outward(a[0] ?? {}) === true);
			if (!outward || !closing()) return t.execute(...a);
			onRefused();
			return CLOSING_REFUSAL;
		},
	});
}
