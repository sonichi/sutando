/**
 * Which Host names a private route of the web client answers to: the rule of
 * local_api_gate.rebinding_safe_host (loopback names, *.localhost, IP literals and declared names).
 */
import { isIP } from 'node:net';

/** `hostname` is a parsed URL's hostname (lower case, IPv6 in brackets). */
export function rebindingSafeHost(hostname: string, allowedHosts = ''): boolean {
	const h = hostname.replace(/^\[|\]$/g, '');
	return h === 'localhost' || h.endsWith('.localhost') || isIP(h) !== 0
		|| allowedHosts.split(',').some(a => a.trim() !== '' && a.trim().toLowerCase() === h);
}
