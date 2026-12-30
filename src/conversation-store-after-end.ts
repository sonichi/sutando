/**
 * Words said while a session closes after a goodbye are logged under a role of their own, after the
 * session-end mark, so no prompt reader takes them as the next session's context. Lines added while a
 * meeting is being transcribed have a role of their own too: kept in the log, not replayed.
 */

export const AFTER_END_SUFFIX = '-after-end';

export const afterEndRole = (role: string): string => `${role}${AFTER_END_SUFFIX}`;

/** True for a raw `ts|role|text` conversation.log line written after a goodbye. */
export function isAfterEndLine(line: string): boolean {
	return (line.split('|', 2)[1] ?? '').endsWith(AFTER_END_SUFFIX);
}

export const IN_MEETING_SUFFIX = '-in-meeting';

export const inMeetingRole = (role: string): string => `${role}${IN_MEETING_SUFFIX}`;

/** True for a raw conversation.log line that no prompt reader replays: written after a goodbye, or in a meeting. */
export function isUnreplayedLine(line: string): boolean {
	return isAfterEndLine(line) || (line.split('|', 2)[1] ?? '').endsWith(IN_MEETING_SUFFIX);
}
