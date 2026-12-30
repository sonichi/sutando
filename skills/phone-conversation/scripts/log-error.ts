/**
 * An error as the phone server's log shows it: where it happened and what kind it is, without a phone
 * number (Twilio repeats the one it refused) and without a request's text (a JSON error quotes it).
 */
export function phoneErrorForLog(err: unknown): string {
	if (err instanceof SyntaxError) return `${err.name} (${(err.stack ?? '').split('\n').find((l) => l.trim().startsWith('at '))?.trim() ?? 'no stack'})`;
	return String(err instanceof Error ? err.stack ?? err.message : err).replace(/\+?\d{7,}/g, '(number)');
}
