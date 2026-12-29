/**
 * Words said while a session closes after a goodbye are logged under a role of their own, after the
 * session-end mark, so no prompt reader takes them as the next session's context.
 */

export const AFTER_END_SUFFIX = '-after-end';

export const afterEndRole = (role: string): string => `${role}${AFTER_END_SUFFIX}`;

/** True for a raw `ts|role|text` conversation.log line written after a goodbye. */
export function isAfterEndLine(line: string): boolean {
	return (line.split('|', 2)[1] ?? '').endsWith(AFTER_END_SUFFIX);
}
