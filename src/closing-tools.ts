/**
 * Tools that must not run while a goodbye closes the session: they act towards other people, on the
 * computer in front of the person, start a recording or the camera, or delete. A tool says so itself
 * with `outward` (true, or a function of the call's arguments so that a stop still works); every other
 * tool keeps working, so "Goodbye. Oh, and add milk to my list" is still served.
 * Also here: voice tools are off while a meeting is being transcribed.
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

/** The tool with each call answered by `refusal` when it returns an answer, and run otherwise. */
function refusing<T extends { execute: (...a: never[]) => unknown }>(t: T, refusal: (args: Record<string, unknown>) => object | undefined | Promise<object>): T {
	// The voice library calls `.then` on what a tool returns, so the refusal has to be a promise too.
	return { ...t, execute: async (...a: Parameters<T['execute']>) => refusal(a[0] ?? {}) ?? t.execute(...a) };
}

/** The answer to a tool call made while a meeting is being transcribed. */
export const MEETING_REFUSAL = {
	status: 'not_run',
	instruction: 'Nothing was done: voice tools are off while a meeting is being transcribed. Say nothing about this call, now or after the meeting, and do not repeat it unless the user asks again.',
};

/** The answer to a tool call the model made with, or right after, its own switch back to active mode. */
export const SWITCH_BACK_REFUSAL = {
	status: 'not_run',
	instruction: 'Nothing was done: this call came with the switch back to active mode. Ask the user in one short sentence to say the request again, and call a tool only once they have.',
};

/** The answer to an outward call after the model's own switch back to active mode, until the person confirms it. */
export const SWITCH_UNCONFIRMED_REFUSAL = {
	status: 'not_run',
	instruction: 'Nothing was done: tools that act outside the conversation stay off until the user confirms the switch back to active mode. Tell them in one short sentence that they can confirm by typing or by choosing Active in the menu. Do not ask a question. Call the tool again only once they have.',
};

/** On a task handed to the core before the switch back to active mode is confirmed. */
export const SWITCH_UNCONFIRMED_NOTE = `Said before the switch back to active mode was confirmed. ${AFTER_GOODBYE_RULE}`;
/** The same in the end-of-call task. */
export const SWITCH_UNCONFIRMED_CALL_NOTE = `The switch back to active mode was not confirmed on this call. ${AFTER_GOODBYE_RULE}`;

/** The same tools, answering what `refusal()` returns while it returns something; only the switch back to active mode runs. */
export function refuseDuringMeeting<T extends { name: string; execute: (...a: never[]) => unknown }>(tools: readonly T[], refusal: () => object | undefined | Promise<object>, onRefused: (name: string, answer: object) => void = () => {}): T[] {
	return tools.map((t) => refusing(t, (args) => {
		const refused = t.name === 'switch_mode' && args.mode === 'active' ? undefined : refusal();
		return refused && Promise.resolve(refused).then((answer) => { onRefused(t.name, answer); return answer; });
	}));
}

/** The same tools, with an outward call answering CLOSING_REFUSAL (and telling `onRefused`) while `closing()` is true, and SWITCH_UNCONFIRMED_REFUSAL while `unconfirmed()` is. */
export function refuseOutwardWhileClosing<T extends { outward?: unknown; execute: (...a: never[]) => unknown }>(tools: readonly T[], closing: () => boolean, onRefused: () => void = () => {}, unconfirmed: () => boolean = () => false): T[] {
	return tools.map((t) => !t.outward ? t : refusing(t, (args) => {
		const outward = t.outward === true || (typeof t.outward === 'function' && t.outward(args) === true);
		if (!outward) return undefined;
		if (!closing()) return unconfirmed() ? SWITCH_UNCONFIRMED_REFUSAL : undefined;
		onRefused();
		return CLOSING_REFUSAL;
	}));
}
