/**
 * The proxy names a reading's account for a person by the rule src/claude_account.py owns:
 * tests/claude-account-identity.test.py runs the same fixture. Two organisations under one
 * sign-in address get different `acct_` labels and different display labels.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { identityFor, identityOf, labelOf, quotaStateFromHeaders, readOauthAccount, recordWithRejection, storedIdentity, writeQuotaFile } from '../skills/quota-tracker/scripts/credential-proxy.ts';

const fx = JSON.parse(readFileSync(new URL('./fixtures/account-identity.parity.json', import.meta.url), 'utf8'));
const byName = (name: string) => fx.cases.find((c: { name: string }) => c.name === name);
const A = byName('org A'), B = byName('org B, same email');
const NOW = '2026-11-20T12:00:00.000Z';
const HEADERS = { 'anthropic-ratelimit-unified-7d-utilization': '0.5' };

test('every fixture case gives the identity and the digest the Python owner gives', () => {
	for (const c of fx.cases) {
		assert.deepEqual(identityOf(c.oauth_account), c.identity, c.name);
		assert.equal(labelOf(c.oauth_account), c.digest ? `acct_${c.digest.slice(0, 6)}` : null, c.name);
		for (const key of Object.keys(identityOf(c.oauth_account) ?? {})) assert.ok(fx.allowed_keys.includes(key), key);
	}
});

test('one email, two organisations: different acct_ labels and different display labels', () => {
	assert.notEqual(labelOf(A.oauth_account), labelOf(B.oauth_account));
	assert.notEqual(identityOf(A.oauth_account)!.label, identityOf(B.oauth_account)!.label);
	assert.equal(identityOf(A.oauth_account)!.email, identityOf(B.oauth_account)!.email);
});

test('the record carries the identity of its own account, and nothing else from the config', () => {
	const read = () => JSON.stringify({ oauthAccount: A.oauth_account, token: 'never-copied' });
	const acct = readOauthAccount('/cfg', read);
	const label = labelOf(acct)!;
	const rec = quotaStateFromHeaders({}, HEADERS, 'm', NOW, label, identityFor(label, acct));
	assert.deepEqual(rec.identity, A.identity);
	assert.equal(rec.account, label);
	assert.ok(!JSON.stringify(rec).includes('never-copied'));
	assert.deepEqual(recordWithRejection(rec, { ts: NOW, status: 429, path: '/v1/messages', snippet: '' }).identity, A.identity);
});

test('an identity is stamped only for the account the request was sent with', () => {
	const label = labelOf(A.oauth_account)!;
	assert.equal(identityFor(label, B.oauth_account), null, 'the config dir moved to another organisation');
	assert.equal(identityFor(null, A.oauth_account), null, 'an unbound request names no account');
	assert.equal(quotaStateFromHeaders({}, HEADERS, 'm', NOW, null, A.identity).identity, undefined);
});

test('a write without an identity keeps the same account\'s name and never another account\'s', () => {
	const a = labelOf(A.oauth_account)!, b = labelOf(B.oauth_account)!;
	const prev = quotaStateFromHeaders({}, HEADERS, 'm', NOW, a, A.identity);
	assert.deepEqual(quotaStateFromHeaders(prev, HEADERS, 'm', NOW, a).identity, A.identity);
	assert.equal(quotaStateFromHeaders(prev, HEADERS, 'm', NOW, b).identity, undefined);
	assert.deepEqual(quotaStateFromHeaders(prev, HEADERS, 'm', NOW, b, B.identity).identity, B.identity);
});

test('a record written before identities reads as unnamed and stays valid', () => {
	const legacy = { account: 'acct_ab12cd', headers: HEADERS };
	assert.equal(storedIdentity(legacy), null);
	assert.equal(storedIdentity({ identity: { email: 'person@example.com' } }), null);
	assert.deepEqual(storedIdentity({ identity: { label: 'L', token: 't' } }), { label: 'L' });
	assert.equal(quotaStateFromHeaders(legacy, HEADERS, 'm', NOW, 'acct_ab12cd').identity, undefined);
});

test('the record is written owner-only, and a wider file already on disk is tightened', { skip: process.platform === 'win32' }, () => {
	const dir = mkdtempSync(join(tmpdir(), 'quota-mode-'));
	try {
		const path = join(dir, 'state', 'quota-state.json');
		const mode = () => statSync(path).mode & 0o777;
		const named = quotaStateFromHeaders({}, HEADERS, 'm', NOW, labelOf(A.oauth_account), A.identity);
		writeQuotaFile(named, path);
		assert.equal(mode(), 0o600);
		assert.deepEqual(JSON.parse(readFileSync(path, 'utf8')).identity, A.identity);
		chmodSync(path, 0o644);
		writeQuotaFile(quotaStateFromHeaders(named, HEADERS, 'm', NOW), path);
		assert.equal(mode(), 0o600, 'a record with no identity is written the same way');
		writeFileSync(path, '{}', { mode: 0o644 });
		chmodSync(path, 0o644);
		writeQuotaFile(named, path);
		assert.equal(mode(), 0o600);
		assert.deepEqual(readdirSync(join(dir, 'state')), ['quota-state.json'], 'no temp file is left behind');
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});
