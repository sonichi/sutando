/**
 * When the proxy saves a refreshed Claude sign-in, the rest of Claude Code's record (the sign-ins of
 * connected tools) stays as it is. A record that can't be read or parsed is not written over, and a
 * renewal is not written over a sign-in that took its place meanwhile. A sign-in that could not be
 * saved (the record is too large for one `security -i` line) is not renewed.
 *
 * `security` is a stand-in, the only program on PATH while a test runs: no real keychain is reached.
 */
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, request as httpRequest, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { CHANGED, createProxyServer, recordWithCred, securityLine, SECURITY_LINE_MAX, whyNotSavable, writeCred, type ProxyDeps } from '../skills/quota-tracker/scripts/credential-proxy.ts';

const SERVICE = 'Claude Code-credentials-01234567';
const OLD = { accessToken: 'made-up-old-access-token', refreshToken: 'made-up-old-refresh', expiresAt: 1, scopes: ['a'] };
const FRESH = { ...OLD, accessToken: 'made-up-fresh-access-token', refreshToken: 'made-up-fresh-refresh', expiresAt: 2 };
const REST = {
	mcpOAuth: { 'Tool|0123456789abcdef': { serverName: 'Tool', accessToken: 'made-up-tool-token', note: 'é "q" \\' } },
	organizationUuid: 'made-up-org',
	somethingNew: [1, null, { a: true }],
};

const FAKE = `#!${process.execPath}
const fs = require('node:fs'), { join } = require('node:path');
const at = (f) => join(__dirname, f), arg = (f) => a[a.indexOf(f) + 1];
let a = process.argv.slice(2);
fs.appendFileSync(at('argv'), a.join(' ') + '\\n');
if (a[0] === '-i') {
	const text = fs.readFileSync(0, 'utf-8');
	if (Buffer.byteLength(text) > 4095 || text.indexOf('\\n') !== text.length - 1) process.exit(1);
	a = [...text.matchAll(/"((?:\\\\.|[^"\\\\])*)"|'((?:\\\\.|[^'\\\\])*)'|(\\S+)/g)]
		.map((m) => m[3] ?? (m[1] ?? m[2]).replace(/\\\\(.)/g, '$1'));
}
if (a[0] === 'add-generic-password') {
	if (fs.existsSync(at('fail-add'))) process.exit(51);
	fs.writeFileSync(at('item'), fs.existsSync(at('after')) ? fs.readFileSync(at('after'), 'utf-8') : arg('-w'));
	fs.appendFileSync(at('writes'), arg('-s') + '/' + arg('-a') + '\\n');
} else if (!fs.existsSync(at('item'))) process.exit(44);
else if (a.includes('-w')) {
	if (fs.existsSync(at('fail-read'))) process.exit(51);
	console.log(fs.readFileSync(at('item'), 'utf-8'));
} else console.log('    "acct"<blob>="someone"');
`;

let box = '', path: string | undefined, logged: string[] = [];
const real = console.error;
const item = (): string => readFileSync(join(box, 'item'), 'utf-8');
const put = (text: string): void => writeFileSync(join(box, 'item'), text);

beforeEach(() => {
	box = mkdtempSync(join(tmpdir(), 'cred-record-'));
	writeFileSync(join(box, 'security'), FAKE);
	chmodSync(join(box, 'security'), 0o755);
	path = process.env.PATH;
	process.env.PATH = box;
	logged = [];
	console.error = (...parts: unknown[]) => { logged.push(parts.join(' ')); };
});
afterEach(() => {
	console.error = real;
	process.env.PATH = path;
	rmSync(box, { recursive: true, force: true });
});

test('a refreshed sign-in replaces only the Claude sign-in; every other part of the record stays', () => {
	put(JSON.stringify({ ...REST, claudeAiOauth: OLD }));
	assert.strictEqual(writeCred(SERVICE, FRESH, OLD), true);
	assert.deepStrictEqual(JSON.parse(item()), { ...REST, claudeAiOauth: FRESH });
	assert.strictEqual(readFileSync(join(box, 'writes'), 'utf-8'), `${SERVICE}/someone\n`);
	assert.match(item(), /^[\x20-\x7e]+$/, 'printable ASCII, so that it is read back as text');
	assert.doesNotMatch(readFileSync(join(box, 'argv'), 'utf-8'), /made-up/);
});

test('a record with nothing but the Claude sign-in is written as before', () => {
	put(JSON.stringify({ claudeAiOauth: OLD }));
	assert.strictEqual(writeCred(SERVICE, FRESH, OLD), true);
	assert.strictEqual(item(), JSON.stringify({ claudeAiOauth: FRESH }));
});

test('a record that cannot be parsed, or holds no Claude sign-in, is left as it is', () => {
	for (const text of ['{"claudeAiOauth":{"accessToken":"cut o', '[]', 'null', '"text"', '{}', JSON.stringify(REST), '7b22617d']) {
		put(text);
		assert.strictEqual(writeCred(SERVICE, FRESH, OLD), false, text);
		assert.strictEqual(item(), text);
	}
	assert.strictEqual(existsSync(join(box, 'writes')), false, 'nothing was written');
	assert.match(logged.join('\n'), /left as it is/);
});

test('a record that cannot be read is left as it is, and so is one whose write fails', () => {
	const text = JSON.stringify({ ...REST, claudeAiOauth: OLD });
	put(text);
	for (const fault of ['fail-read', 'fail-add']) {
		writeFileSync(join(box, fault), '');
		assert.strictEqual(writeCred(SERVICE, FRESH, OLD), false, fault);
		assert.strictEqual(item(), text, fault);
		rmSync(join(box, fault));
	}
	assert.strictEqual(existsSync(join(box, 'writes')), false);
	assert.match(logged.join('\n'), /FAILED: 51/);
	assert.doesNotMatch(logged.join('\n'), /made-up/, 'no part of the record is logged');
});

test('a missing item is not created', () => {
	assert.strictEqual(writeCred(SERVICE, FRESH, OLD), false);
	assert.strictEqual(existsSync(join(box, 'item')), false);
});

test('recordWithCred keeps the order and the values of the rest', () => {
	assert.strictEqual(recordWithCred('{"a":1,"claudeAiOauth":{"x":1},"b":"é"}\n', FRESH),
		`{"a":1,"claudeAiOauth":${JSON.stringify(FRESH)},"b":"\\u00e9"}`);
});

test('the line is the one the account switch makes', () => {
	type Case = { case: string; service: string; account: string; secret?: string; repeat?: [string, number]; bytes?: number | null; line: string | null };
	const { cases } = JSON.parse(readFileSync(new URL('./fixtures/security-line.parity.json', import.meta.url), 'utf-8')) as { cases: Case[] };
	assert.ok(cases.length > 15);
	for (const c of cases) {
		const made = securityLine(c.service, c.account, c.secret ?? c.repeat![0].repeat(c.repeat![1]));
		const got = 'line' in made ? made.line : made.why === 'too large' ? made.why : 'bad name';
		if (c.bytes) assert.strictEqual(Buffer.byteLength(got), c.bytes, c.case);
		else assert.strictEqual(got, c.line, c.case);
	}
});

const sized = (n: number): string => {
	const record = { mcpOAuth: { 'Tool|0123456789abcdef': { accessToken: '' } }, claudeAiOauth: OLD };
	const line = (): number => {
		const made = securityLine(SERVICE, 'someone', JSON.stringify(record));
		return 'line' in made ? Buffer.byteLength(made.line) : Infinity;
	};
	record.mcpOAuth['Tool|0123456789abcdef'].accessToken = 't'.repeat(n - line());
	return JSON.stringify(record);
};

test('whether a renewed sign-in could be saved is known before one is made, with room for a longer token', () => {
	put(sized(SECURITY_LINE_MAX - 100));
	assert.strictEqual(whyNotSavable(SERVICE, OLD), '');
	put(sized(SECURITY_LINE_MAX - 99));
	assert.strictEqual(whyNotSavable(SERVICE, OLD), 'too large');
	put('not a record');
	assert.match(whyNotSavable(SERVICE, OLD), /can't be read/);
	writeFileSync(join(box, 'fail-read'), '');
	assert.match(whyNotSavable(SERVICE, OLD), /can't be read/);
	rmSync(join(box, 'item'));
	assert.match(whyNotSavable(SERVICE, OLD), /account not found/);
});

test('a token that comes back too long to save leaves the record as it is', () => {
	const text = sized(SECURITY_LINE_MAX - 100);
	put(text);
	assert.strictEqual(writeCred(SERVICE, { ...OLD, accessToken: 'y'.repeat(400) }, OLD), false);
	assert.strictEqual(item(), text);
	assert.match(logged.join('\n'), /too large/);
});

const listen = async (server: Server): Promise<number> => {
	await new Promise<void>((done) => server.listen(0, '127.0.0.1', done));
	return (server.address() as AddressInfo).port;
};
const ask = (port: number): Promise<void> => new Promise((done, fail) => {
	const req = httpRequest({ hostname: '127.0.0.1', port, path: '/v1/messages', method: 'POST', headers: { authorization: 'Bearer client' } },
		(res) => { res.resume(); res.on('end', done); });
	req.on('error', fail);
	req.end('{}');
});

const OTHER = { accessToken: 'made-up-other-account', refreshToken: 'made-up-other-refresh', expiresAt: 9e12 };

test('a renewal is written only over the sign-in it renews', () => {
	for (const there of [OTHER, { ...OLD, refreshToken: 'made-up-renewed-elsewhere' }, { accessToken: 'made-up' }, null]) {
		const text = JSON.stringify({ ...REST, claudeAiOauth: there });
		put(text);
		assert.strictEqual(writeCred(SERVICE, FRESH, OLD), CHANGED);
		assert.strictEqual(whyNotSavable(SERVICE, OLD), CHANGED);
		assert.strictEqual(item(), text);
	}
	assert.strictEqual(existsSync(join(box, 'writes')), false);
});

test('a sign-in that takes its place between the write and the read-back is a change; a write that did not land is a failure', () => {
	const old = JSON.stringify({ ...REST, claudeAiOauth: OLD });
	for (const [after, want] of [[JSON.stringify({ ...REST, claudeAiOauth: OTHER }), CHANGED], [old, false],
		[JSON.stringify({ claudeAiOauth: FRESH }), false], ['cut o', false], ['{}', false]] as const) {
		put(old);
		writeFileSync(join(box, 'after'), after);
		assert.strictEqual(writeCred(SERVICE, FRESH, OLD), want, after);
	}
});

/** One request through a proxy whose stored sign-in is near expiry, the account switched at `at`; what was seen. */
async function switchedDuring(at: 'check' | 'renewal'): Promise<{ sent: string[]; renewals: number; exits: number; said: string[] }> {
	const sent: string[] = [], said: string[] = [];
	let renewals = 0, exits = 0;
	const switched = JSON.stringify({ ...REST, claudeAiOauth: OTHER });
	put(JSON.stringify({ ...REST, claudeAiOauth: { ...OLD, expiresAt: 200_000 } }));
	const upstream = createServer((req, res) => { sent.push(String(req.headers.authorization)); res.end('{}'); });
	const proxy = createProxyServer({
		scopedItem: null, configDir: '', request: httpRequest as unknown as ProxyDeps['request'],
		upstreamUrl: new URL(`http://127.0.0.1:${await listen(upstream)}`),
		readCredCandidates: () => [{ service: SERVICE, oauth: JSON.parse(item()).claudeAiOauth }],
		whyNotSavable: (service, oauth) => { if (at === 'check') put(switched); return whyNotSavable(service, oauth); },
		refreshAccessToken: async () => { renewals += 1; put(switched); return FRESH; },
		updateQuotaState: () => {}, recordCredentialState: () => {}, readAccount: () => null,
		now: () => 0, giveUpAfter: 1, exitProcess: () => { exits += 1; },
	});
	const say = console.log;
	console.log = (...parts: unknown[]) => { said.push(parts.join(' ')); };
	try {
		await ask(await listen(proxy));
	} finally {
		console.log = say;
		proxy.close();
		upstream.close();
	}
	assert.strictEqual(item(), switched, 'the sign-in switched to is left alone');
	return { sent, renewals, exits, said: said.filter((l) => l.includes(CHANGED)) };
}

test('an account switched while the old one is renewed stays, is used at once, and is no failure', async () => {
	for (const [at, renewals] of [['renewal', 1], ['check', 0]] as const) {
		const got = await switchedDuring(at);
		assert.deepStrictEqual({ ...got, said: got.said.length }, { sent: [`Bearer ${OTHER.accessToken}`], renewals, exits: 0, said: 1 }, at);
		assert.doesNotMatch(got.said.join(), /made-up/);
		assert.strictEqual(/the account used before may need a new sign-in/.test(got.said.join()), renewals === 1, 'told only when a renewal was spent');
	}
	assert.deepStrictEqual(logged.filter((l) => l.includes('[Proxy]')), [], 'nothing is told as an error');
});

test('a record too large is not renewed: the old sign-in is used while it lasts, and it is said once', async () => {
	const sent: string[] = [];
	let now = 0, renewals = 0, exits = 0;
	const upstream = createServer((req, res) => { sent.push(String(req.headers.authorization)); res.end('{}'); });
	const proxy = createProxyServer({
		scopedItem: null, configDir: '', request: httpRequest as unknown as ProxyDeps['request'],
		upstreamUrl: new URL(`http://127.0.0.1:${await listen(upstream)}`),
		readCredCandidates: () => [{ service: SERVICE, oauth: JSON.parse(item()).claudeAiOauth }],
		refreshAccessToken: async () => { renewals += 1; return { ...FRESH, expiresAt: 9e12 }; },
		updateQuotaState: () => {}, recordCredentialState: () => {}, readAccount: () => null,
		now: () => now, giveUpAfter: 1, exitProcess: () => { exits += 1; },
	});
	const say = console.log;
	console.log = () => {};
	try {
		const port = await listen(proxy), old = { ...OLD, expiresAt: 200_000 };
		const big = JSON.stringify({ ...JSON.parse(sized(4000)), pad: 'p'.repeat(200), claudeAiOauth: old });
		put(big);
		await ask(port);                            // 200 s left: inside the window in which it is renewed
		now = 60_000;                               // past the wait, still too large
		await ask(port);
		assert.deepStrictEqual([sent, renewals, exits, item()], [[`Bearer ${OLD.accessToken}`, `Bearer ${OLD.accessToken}`], 0, 0, big]);
		assert.deepStrictEqual(logged.filter((l) => l.includes('[Proxy]')).map((l) => l.replace(/^\S+ /, '')), ['[Proxy] OAuth token not refreshed: too large']);
		now = 250_000;                              // expired: the session's own credential goes up as it is
		await ask(port);
		assert.deepStrictEqual([sent[2], renewals, exits], ['Bearer client', 0, 0]);
		put(JSON.stringify({ ...REST, claudeAiOauth: old }));   // it fits again
		now = 300_000;
		await ask(port);
		assert.deepStrictEqual([sent[3], renewals], [`Bearer ${FRESH.accessToken}`, 1]);
		assert.deepStrictEqual(JSON.parse(item()).mcpOAuth, REST.mcpOAuth);
	} finally {
		console.log = say;
		proxy.close();
		upstream.close();
	}
});
