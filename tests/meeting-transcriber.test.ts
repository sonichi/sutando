import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { GeminiLiveSetup } from 'bodhi-realtime-agent';
import { resolveCredential, type ResolvedCredential } from '../src/credential-resolver.js';
import { transcriberSignIn } from '../src/meeting-transcriber.js';

const ask = (s: ReturnType<typeof transcriberSignIn>) => s.credentialProvider!({} as GeminiLiveSetup, new AbortController().signal);

describe('how the note-taking connection signs in', () => {
	it('a permanent key is used as before', () => {
		assert.deepEqual(transcriberSignIn('AIza-example'), { apiKey: 'AIza-example' });
	});

	it('a temporary token goes through the provider, which reads the current one each time', async () => {
		let now: ResolvedCredential = { key: 'auth_tokens/one', source: 'managed', expiresAtMs: 1000 };
		const signIn = transcriberSignIn('auth_tokens/one', () => now);
		assert.equal(signIn.apiKey, undefined);
		assert.deepEqual(await ask(signIn), { apiKey: 'auth_tokens/one', expiresAtMs: 1000 });
		now = { key: 'auth_tokens/two', source: 'managed', expiresAtMs: 2000 };
		assert.deepEqual(await ask(signIn), { apiKey: 'auth_tokens/two', expiresAtMs: 2000 }, 'renewed during the meeting');
		now = { key: '', source: 'none' };
		await assert.rejects(ask(signIn), /no voice key/);
	});

	it('a token without a recorded expiry still gets a usable one', async () => {
		const got = await ask(transcriberSignIn('auth_tokens/one', () => ({ key: 'auth_tokens/one', source: 'env' })));
		assert.ok(got.expiresAtMs > Date.now() + 10 * 60_000);
	});

	it('the resolver reports when the managed token expires, and nothing when that is unreadable', () => {
		const dir = mkdtempSync(join(tmpdir(), 'signin-'));
		const managedPath = join(dir, 'managed.json');
		const read = (expireTime?: unknown) => {
			writeFileSync(managedPath, JSON.stringify({ capabilities: { 'gemini-voice': { key: 'auth_tokens/one', expireTime } } }));
			return resolveCredential('gemini-voice', { managedPath });
		};
		try {
			assert.equal(read('2026-12-30T08:00:00Z').expiresAtMs, Date.UTC(2026, 11, 30, 8));
			assert.equal('expiresAtMs' in read('soon'), false);
			assert.equal('expiresAtMs' in read(), false);
			assert.equal(read({ toString: null }).key, 'auth_tokens/one', 'a malformed expiry never throws');
		} finally { rmSync(dir, { recursive: true, force: true }); }
	});
});
