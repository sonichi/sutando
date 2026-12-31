/**
 * How meeting mode's note-taking connection signs in to Gemini. The built-in voice key is a
 * temporary Live token, which Google refuses as a plain API key; bodhi sends it the right way
 * only through a credential provider, asked again for every connection.
 */

import type { GeminiCredentialProvider } from 'bodhi-realtime-agent';
import { isLiveToken, resolveCredential, type ResolvedCredential } from './credential-resolver.js';

/** Assumed life of a token whose expiry is not recorded; Google still closes it when it really ends. */
const UNKNOWN_EXPIRY_MS = 60 * 60_000;

export type TranscriberSignIn =
	| { apiKey: string; credentialProvider?: never }
	| { credentialProvider: GeminiCredentialProvider; apiKey?: never };

/** `resolve` is read per connection, so a token renewed during a long meeting is picked up. */
export function transcriberSignIn(
	key: string,
	resolve: () => ResolvedCredential = () => resolveCredential('gemini-voice'),
): TranscriberSignIn {
	if (!isLiveToken(key)) return { apiKey: key };
	return {
		credentialProvider: async () => {
			const now = resolve();
			if (!now.key) throw new Error('no voice key');
			return { apiKey: now.key, expiresAtMs: now.expiresAtMs ?? Date.now() + UNKNOWN_EXPIRY_MS };
		},
	};
}
