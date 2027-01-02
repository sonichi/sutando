/**
 * When the proxy saves a refreshed Claude sign-in, the rest of Claude Code's record (the sign-ins of
 * connected tools) stays as it is. A record that can't be read or parsed is not written over.
 *
 * `security` is a stand-in, the only program on PATH while a test runs: no real keychain is reached.
 */
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { recordWithCred, writeCred } from '../skills/quota-tracker/scripts/credential-proxy.ts';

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
const a = process.argv.slice(2), at = (f) => join(__dirname, f), arg = (f) => a[a.indexOf(f) + 1];
if (a[0] === 'add-generic-password') {
	if (fs.existsSync(at('fail-add'))) process.exit(51);
	fs.writeFileSync(at('item'), arg('-w'));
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
	assert.strictEqual(writeCred(SERVICE, FRESH), true);
	assert.deepStrictEqual(JSON.parse(item()), { ...REST, claudeAiOauth: FRESH });
	assert.strictEqual(readFileSync(join(box, 'writes'), 'utf-8'), `${SERVICE}/someone\n`);
});

test('a record with nothing but the Claude sign-in is written as before', () => {
	put(JSON.stringify({ claudeAiOauth: OLD }));
	assert.strictEqual(writeCred(SERVICE, FRESH), true);
	assert.strictEqual(item(), JSON.stringify({ claudeAiOauth: FRESH }));
});

test('a record that cannot be parsed, or holds no Claude sign-in, is left as it is', () => {
	for (const text of ['{"claudeAiOauth":{"accessToken":"cut o', '[]', 'null', '"text"', '{}', JSON.stringify(REST), '7b22617d']) {
		put(text);
		assert.strictEqual(writeCred(SERVICE, FRESH), false, text);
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
		assert.strictEqual(writeCred(SERVICE, FRESH), false, fault);
		assert.strictEqual(item(), text, fault);
		rmSync(join(box, fault));
	}
	assert.strictEqual(existsSync(join(box, 'writes')), false);
	assert.match(logged.join('\n'), /FAILED: 51/);
	assert.doesNotMatch(logged.join('\n'), /made-up/, 'no part of the record is logged');
});

test('a missing item is not created', () => {
	assert.strictEqual(writeCred(SERVICE, FRESH), false);
	assert.strictEqual(existsSync(join(box, 'item')), false);
});

test('recordWithCred keeps the order and the values of the rest', () => {
	assert.strictEqual(recordWithCred('{"a":1,"claudeAiOauth":{"x":1},"b":"é"}\n', FRESH),
		`{"a":1,"claudeAiOauth":${JSON.stringify(FRESH)},"b":"é"}`);
});
