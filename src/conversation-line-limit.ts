/**
 * Size limits for one conversation.log line. A spoken turn is written whole unless the host sets
 * SUTANDO_LOG_LINE_MAX_CHARS; a prompt that replays log lines keeps its own, fixed size.
 */

const explicit = Number(process.env.SUTANDO_LOG_LINE_MAX_CHARS);

/** The host's explicit limit for a written line; none (whole) when the setting is absent. */
export const LOG_WRITE_MAX_CHARS = explicit > 0 ? explicit : Infinity;

/** A task result (Sutando's written answer, not a spoken turn) keeps the long-standing size. */
export const RESULT_LOG_MAX_CHARS = explicit > 0 ? explicit : 2000;

/** What a prompt takes from one log line's text: the size lines had when they were cut on write. */
export const PROMPT_LINE_MAX_CHARS = explicit > 0 ? explicit : 2000;

/** Phone lines were cut to this many characters after their `[call-...] ` tag. */
export const PHONE_LINE_MAX_CHARS = 200;

/** The text of a phone turn's log line: its call tag, then the turn on one line, whole. */
export function phoneLogText(callType: string, text: string): string {
	return `[${callType}] ${text.replace(/\n/g, ' ').slice(0, LOG_WRITE_MAX_CHARS)}`;
}

export function promptLineText(role: string, text: string): string {
	if (role.startsWith('phone-')) {
		const tag = /^\[[^\]]*\] /.exec(text)?.[0] ?? '';
		return tag + text.slice(tag.length, tag.length + PHONE_LINE_MAX_CHARS);
	}
	return text.slice(0, PROMPT_LINE_MAX_CHARS);
}
