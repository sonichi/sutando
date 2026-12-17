/**
 * A core launch sends its per-launch client secret as its bearer. For a registered secret the proxy
 * puts the active account's setup token in its place, else that account's own sign-in; an unknown or
 * superseded secret is refused here and never forwarded. Following a switch needs no restart: the
 * account is read once per request. Keychain, upstream and clock are injected; every value is fake.
 */
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert';
import { createServer as createHttpServer, request as httpRequest, type Server, type IncomingMessage, type ServerResponse } from 'node:http';
import type { request as httpsRequest } from 'node:https';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
	createProxyServer, scopedKeychainService, setupTokenStore, accountKeyOf, accountSnapshotOf, shouldBind,
	clientRegistry, processStart, START_CACHE_MS, isRegisteredClient, CLIENT_PREFIX, SETUP_TOKEN_SERVICE_PREFIX,
	type ProxyDeps, type SetupTokens,
} from '../skills/quota-tracker/scripts/credential-proxy.ts';

const CORE_DIR = '/ws/.claude-sutando';
const SCOPED = scopedKeychainService(CORE_DIR) as string;
const HOUR = 3600_000;
const KEY_A = 'aaaaaaaaaaaaaaaa';
const KEY_B = 'bbbbbbbbbbbbbbbb';
const LOGIN = { [KEY_A]: 'fake-login-of-account-a-11111', [KEY_B]: 'fake-login-of-account-b-22222' };
const SECRET = `${CLIENT_PREFIX}${'1'.repeat(64)}`;
const OLD_SECRET = `${CLIENT_PREFIX}${'0'.repeat(64)}`;
const CLIENT_AUTH = `Bearer ${SECRET}`;

let now = 1_700_000_000_000;
let active: string | null = KEY_A;
let setup: Record<string, string> = {};
let loginPresent = true;
let registered: string[] = [SECRET];
let upstreamAuth: Array<string | undefined> = [];
let upstreamHandler: (req: IncomingMessage, res: ServerResponse) => void = () => {};
let credentialStates: string[] = [];
let quotaAccounts: Array<string | null | undefined> = [];
let logs: string[] = [];
const servers: Server[] = [];
const realLog = console.log;
const realError = console.error;

const ok = (_req: IncomingMessage, res: ServerResponse) => {
	res.writeHead(200, { 'content-type': 'application/json', 'anthropic-ratelimit-unified-status': 'allowed' });
	res.end('{"ok":true}');
};

const lookups: string[] = [];
const fakeLookup = async (service: string) => {
	lookups.push(service);
	const key = service.slice(SETUP_TOKEN_SERVICE_PREFIX.length);
	return setup[key] ? { state: 'found' as const, value: setup[key] } : { state: 'absent' as const, value: '' };
};

beforeEach(() => {
	now = 1_700_000_000_000;
	active = KEY_A;
	setup = {};
	loginPresent = true;
	registered = [SECRET];
	upstreamAuth = [];
	upstreamHandler = ok;
	credentialStates = [];
	quotaAccounts = [];
	logs = [];
	lookups.length = 0;
	console.log = (...a: unknown[]) => { logs.push(a.map(String).join(' ')); };
	console.error = (...a: unknown[]) => { logs.push(a.map(String).join(' ')); };
});

afterEach(async () => {
	console.log = realLog;
	console.error = realError;
	await Promise.all(servers.splice(0).map((s) => new Promise((r) => s.close(r))));
});

function listen(s: Server): Promise<number> {
	servers.push(s);
	return new Promise((resolve) => s.listen(0, '127.0.0.1', () => resolve((s.address() as { port: number }).port)));
}

async function startProxy(extra: Partial<ProxyDeps> = {}): Promise<number> {
	const upstreamPort = await listen(createHttpServer((req, res) => {
		upstreamAuth.push(req.headers['authorization'] as string | undefined);
		upstreamHandler(req, res);
	}));
	return listen(createProxyServer({
		// The folder's sign-in item follows the active account, as the account switch writes it.
		readCredCandidates: () => (loginPresent && active
			? [{ service: SCOPED, oauth: { accessToken: LOGIN[active as keyof typeof LOGIN], expiresAt: now + HOUR } }] : []),
		scopedItem: SCOPED,
		configDir: CORE_DIR,
		writeCred: () => true,
		refreshAccessToken: async () => null,
		request: httpRequest as unknown as typeof httpsRequest,
		upstreamUrl: new URL(`http://127.0.0.1:${upstreamPort}`),
		updateQuotaState: (_h, _m, account) => { quotaAccounts.push(account); },
		recordRejection: () => {},
		recordCredentialState: (s) => { credentialStates.push(s); },
		readAccount: () => null,
		accountSnapshot: () => (active ? { key: active, label: `acct_${active.slice(0, 6)}` } : null),
		setupTokens: setupTokenStore(fakeLookup, () => now),
		clientSecrets: async () => registered,
		now: () => now,
		idleTimeoutMs: 5000,
		...extra,
	}));
}

function call(port: number, headers: Record<string, string>): Promise<{ status: number; body: string }> {
	return new Promise((resolve, reject) => {
		const req = httpRequest({ hostname: '127.0.0.1', port, path: '/v1/messages', method: 'POST', headers }, (res) => {
			const chunks: Buffer[] = [];
			res.on('data', (c) => chunks.push(c));
			res.on('end', () => resolve({ status: res.statusCode ?? 0, body: Buffer.concat(chunks).toString() }));
		});
		req.on('error', reject);
		req.end('{"model":"x"}');
	});
}

const assertNoSecretLogged = () => {
	for (const s of [...Object.values(LOGIN), ...Object.values(setup), SECRET, OLD_SECRET]) {
		assert.ok(!logs.some((l) => l.includes(s)), `a credential reached the log: ${s.slice(0, 8)}…`);
	}
};

test('switching accounts: A token, B login, B token, back to A token, with no restart; quota per account', async () => {
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa' };
	const port = await startProxy();

	await call(port, { authorization: CLIENT_AUTH });
	active = KEY_B;
	await call(port, { authorization: CLIENT_AUTH });
	setup[KEY_B] = 'fake-setup-token-of-b-bbbbb';
	now += 61_000; // the cached "B has none" expires; the background re-read lands for the next request
	await call(port, { authorization: CLIENT_AUTH });
	await call(port, { authorization: CLIENT_AUTH });
	active = KEY_A;
	await call(port, { authorization: CLIENT_AUTH });

	assert.deepEqual(upstreamAuth, [
		`Bearer ${setup[KEY_A]}`,
		`Bearer ${LOGIN[KEY_B]}`,
		`Bearer ${LOGIN[KEY_B]}`, // served from the cache while the re-read runs off the request path
		`Bearer ${setup[KEY_B]}`,
		`Bearer ${setup[KEY_A]}`,
	]);
	// Setup-token requests are attributed to the account whose token was sent (the login ones are unbound here).
	assert.deepEqual([quotaAccounts[0], quotaAccounts[3], quotaAccounts[4]], ['acct_aaaaaa', 'acct_bbbbbb', 'acct_aaaaaa']);
	assertNoSecretLogged();
});

test('the account is read once per request: key and quota label come from the same snapshot', async () => {
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa', [KEY_B]: 'fake-setup-token-of-b-bbbbb' };
	let reads = 0;
	// Each read flips the account, as a switch landing between two reads would.
	const port = await startProxy({
		accountSnapshot: () => { reads += 1; const k = reads % 2 ? KEY_A : KEY_B; return { key: k, label: `acct_${k.slice(0, 6)}` }; },
	});
	await call(port, { authorization: CLIENT_AUTH });
	assert.equal(reads, 1);
	assert.equal(upstreamAuth[0], `Bearer ${setup[KEY_A]}`);
	assert.equal(quotaAccounts[0], 'acct_aaaaaa');
});

test("after a relaunch the previous launch's secret is refused with a 401: no sign-in injected, nothing forwarded", async () => {
	registered = [SECRET]; // the relaunch replaced OLD_SECRET
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa' };
	const port = await startProxy();
	const r = await call(port, { authorization: `Bearer ${OLD_SECRET}` });
	assert.equal(r.status, 401);
	assert.match(r.body, /client secret is not current/);
	assert.deepEqual(upstreamAuth, []);
	assertNoSecretLogged();
});

test('the secret must match exactly: a longer value with the right prefix is refused', async () => {
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa' };
	const port = await startProxy();
	for (const bad of [`${SECRET}0`, SECRET.slice(0, -1), `${CLIENT_PREFIX}x`]) {
		const r = await call(port, { authorization: `Bearer ${bad}` });
		assert.equal(r.status, 401, bad.slice(0, 20));
	}
	assert.deepEqual(upstreamAuth, []);
	assert.equal(isRegisteredClient(`Bearer ${SECRET}`, [SECRET]), true);
	assert.equal(isRegisteredClient(`bearer ${SECRET}`, [SECRET]), false);
	assert.equal(isRegisteredClient(`Bearer ${SECRET} `, [SECRET]), false);
	assert.equal(isRegisteredClient(undefined, [SECRET]), false);
});

test('a registered client with no setup token and no sign-in is a 401 from the proxy; the secret is never forwarded', async () => {
	loginPresent = false;
	const port = await startProxy();
	const r = await call(port, { authorization: CLIENT_AUTH });
	assert.equal(r.status, 401);
	assert.deepEqual(upstreamAuth, []);
});

test('the secret is stripped even beside another credential header', async () => {
	loginPresent = false;
	const port = await startProxy();
	await call(port, { authorization: CLIENT_AUTH, 'x-api-key': 'fake-api-key-zzzz' });
	assert.equal(upstreamAuth[0], undefined);
});

test('a session without a client secret (a worker on its own folder) is handled as before: no setup token', async () => {
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa' };
	const port = await startProxy();
	await call(port, { authorization: 'Bearer fake-worker-own-login-wwww' });
	assert.equal(upstreamAuth[0], `Bearer ${LOGIN[KEY_A]}`, 'the setup token goes only to a registered client');
	assert.deepEqual(lookups, []);
});

test('rotation: a refused setup token is re-read at once and the request retried with the new one', async () => {
	setup = { [KEY_A]: 'fake-setup-token-old-aaaaa' };
	const port = await startProxy();
	await call(port, { authorization: CLIENT_AUTH });
	setup[KEY_A] = 'fake-setup-token-new-aaaaa';
	upstreamHandler = (req, res) => {
		if (req.headers['authorization'] === 'Bearer fake-setup-token-old-aaaaa') {
			res.writeHead(401, { 'content-type': 'application/json' });
			res.end('{"error":{"type":"authentication_error"}}');
			return;
		}
		ok(req, res);
	};
	const r = await call(port, { authorization: CLIENT_AUTH });
	assert.equal(r.status, 200);
	assert.deepEqual(upstreamAuth.slice(1), ['Bearer fake-setup-token-old-aaaaa', 'Bearer fake-setup-token-new-aaaaa']);
	assertNoSecretLogged();
});

test('a refused setup token with nothing newer is a 401, never a fall back to the sign-in', async () => {
	setup = { [KEY_A]: 'fake-setup-token-dead-aaaa' };
	upstreamHandler = (_req, res) => {
		res.writeHead(401, { 'content-type': 'application/json' });
		res.end('{"error":{"type":"authentication_error"}}');
	};
	const port = await startProxy();
	const r = await call(port, { authorization: CLIENT_AUTH });
	assert.equal(r.status, 401);
	assert.match(r.body, /setup token stored for this account was refused/);
	assert.deepEqual(upstreamAuth, ['Bearer fake-setup-token-dead-aaaa']);
	assert.ok(credentialStates.includes('exhausted'));
});

test('setupTokenStore: two parallel first reads both get the token (single flight)', async () => {
	let reads = 0;
	let release: () => void = () => {};
	const gate = new Promise<void>((r) => { release = r; });
	const store = setupTokenStore(async () => { reads += 1; await gate; return { state: 'found', value: 'TOK' }; }, () => 0);
	const both = Promise.all([store.get(KEY_A), store.get(KEY_A)]);
	release();
	assert.deepEqual(await both, ['TOK', 'TOK']);
	assert.equal(reads, 1);
});

test('setupTokenStore: cached per TTL; an unreadable Keychain backs off and keeps the value', async () => {
	let t = 0;
	let reads = 0;
	let state: 'found' | 'absent' | 'error' = 'found';
	const store: SetupTokens = setupTokenStore(async () => { reads += 1; return { state, value: state === 'found' ? `v${reads}` : '' }; }, () => t, 1000, 8000);
	assert.equal(await store.get(KEY_A), 'v1');
	assert.equal(await store.get(KEY_A), 'v1');
	assert.equal(reads, 1);
	t = 1000;
	state = 'error';
	assert.equal(await store.get(KEY_A), 'v1'); // stale value served while the re-read runs
	await new Promise((r) => setImmediate(r));
	assert.equal(reads, 2);
	t = 2500; // the error doubled the wait to 2000 ms: not due yet
	await store.get(KEY_A);
	assert.equal(reads, 2);
	t = 3000;
	state = 'absent';
	await store.get(KEY_A);
	await new Promise((r) => setImmediate(r));
	assert.equal(await store.get(KEY_A), '', 'an absent item clears the token');
});

test('a secret expires with its launch: honoured only while the recorded pid is the same process (start time)', async () => {
	const dir = mkdtempSync(join(tmpdir(), 'clients-'));
	try {
		const path = join(dir, 'clients');
		const GEN = '0123456789abcdef';
		const START = 'Mon Nov 30 14:00:00 2026';
		const live = new Map<number, string>([[4242, START]]);
		let t = 0;
		let probes = 0;
		const read = clientRegistry(path, async (pid) => { probes++; return live.get(pid) ?? null; }, () => t);
		assert.deepEqual(await read(), [], 'no registry: nothing');
		writeFileSync(path, `core-x ${SECRET} ${GEN}\nworker-y junk ${GEN}\nbad line ${SECRET} ${GEN}\ncore-z ${SECRET}\n`);
		assert.deepEqual(await read(), [], 'registered but not yet started (no pid): refused; a line without a generation too');
		writeFileSync(join(dir, `pid-core-x.${GEN}`), `4242 ${GEN} ${START}\n`);
		assert.deepEqual(await read(), [SECRET], 'running launch: honoured');
		const before = probes;
		await read();
		assert.equal(probes, before, 'the start time is cached briefly, not probed per request');
		t += 10_000;
		live.delete(4242);
		assert.deepEqual(await read(), [], 'launch ended: refused');
		t += 10_000;
		live.set(4242, 'Mon Nov 30 15:00:00 2026');
		assert.deepEqual(await read(), [], 'pid reused by another process (other start time): refused');
		writeFileSync(join(dir, `pid-core-x.${GEN}`), `4242 ${START}\n`);
		live.set(4242, START);
		t += 10_000;
		assert.deepEqual(await read(), [], 'a record without its generation: refused');
		writeFileSync(join(dir, `pid-core-x.${GEN}`), `4242 ${GEN}\n`);
		assert.deepEqual(await read(), [], 'a record without its start time: refused');
		writeFileSync(join(dir, `pid-core-x.${GEN}`), 'not-a-pid');
		assert.deepEqual(await read(), [], 'garbage pid: refused');
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test('a record of an earlier launch of the same session is never used, and publishing late does not break the current one', async () => {
	const dir = mkdtempSync(join(tmpdir(), 'clients-'));
	try {
		const path = join(dir, 'clients');
		const OLD = '0123456789abcdef';
		const NEW = 'ffffffffffffffff';
		const START = 'Mon Nov 30 14:00:00 2026';
		const read = clientRegistry(path, async (pid) => (pid === 4242 || pid === 5151 ? START : null));
		// The session was relaunched: its line carries the new generation; the earlier launch's claude still runs.
		writeFileSync(path, `core-x ${SECRET} ${NEW}\n`);
		writeFileSync(join(dir, `pid-core-x.${OLD}`), `4242 ${OLD} ${START}\n`);
		assert.deepEqual(await read(), [], 'the stale record does not admit the new secret');
		writeFileSync(join(dir, `pid-core-x.${NEW}`), `5151 ${NEW} ${START}\n`);
		assert.deepEqual(await read(), [SECRET], 'the new launch\'s own record does');
		writeFileSync(join(dir, `pid-core-x.${OLD}`), `4242 ${OLD} ${START}\n`); // the older launch publishes late
		assert.deepEqual(await read(), [SECRET], 'a late older record leaves the current launch working');
		writeFileSync(join(dir, `pid-core-x.${NEW}`), `5151 ${OLD} ${START}\n`);
		assert.deepEqual(await read(), [], 'a record whose content names another generation is refused');
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test('the start-time cache runs on a monotonic clock by default', async () => {
	const dir = mkdtempSync(join(tmpdir(), 'clients-'));
	const realNow = Date.now;
	try {
		const path = join(dir, 'clients');
		const GEN = '0123456789abcdef';
		let alive = true;
		// Stubbed before the registry exists, so a default that captured Date.now would get this one.
		let wallCalls = 0;
		let wall = realNow();
		Date.now = () => { wallCalls++; wall -= 3_600_000; return wall; }; // steps back an hour per read
		const read = clientRegistry(path, async () => (alive ? 'Mon Nov 30 14:00:00 2026' : null));
		writeFileSync(path, `core-x ${SECRET} ${GEN}\n`);
		writeFileSync(join(dir, `pid-core-x.${GEN}`), `4242 ${GEN} Mon Nov 30 14:00:00 2026\n`);
		assert.deepEqual(await read(), [SECRET]);
		alive = false;
		await new Promise((r) => setTimeout(r, START_CACHE_MS + 200));
		assert.deepEqual(await read(), [], 'refused once the window has really passed, whatever the wall clock says');
		assert.equal(wallCalls, 0, 'the default clock never reads the wall clock');
	} finally {
		Date.now = realNow;
		rmSync(dir, { recursive: true, force: true });
	}
});

test('expiry after exit is bounded by START_CACHE_MS: honoured within the window, refused after it', async () => {
	const dir = mkdtempSync(join(tmpdir(), 'clients-'));
	try {
		const path = join(dir, 'clients');
		const GEN = '0123456789abcdef';
		const START = 'Mon Nov 30 14:00:00 2026';
		let alive = true;
		let t = 1_000;
		const read = clientRegistry(path, async () => (alive ? START : null), () => t);
		writeFileSync(path, `core-x ${SECRET} ${GEN}\n`);
		writeFileSync(join(dir, `pid-core-x.${GEN}`), `4242 ${GEN} ${START}\n`);
		assert.deepEqual(await read(), [SECRET]);
		alive = false; // claude exits right after the probe
		t += START_CACHE_MS - 1;
		assert.deepEqual(await read(), [SECRET], 'still within the window: honoured');
		t += 1;
		assert.deepEqual(await read(), [], 'at the window\'s end: refused');
		assert.equal(START_CACHE_MS, 5_000, 'the documented window');
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test('processStart reads a live process and returns null for one that is gone', async () => {
	const mine = await processStart(process.pid);
	assert.ok(mine && /\d{4}$/.test(mine), `own start time: ${mine}`);
	assert.equal(await processStart(2 ** 22 + 12345), null);
});

test('a caller outside the session cannot trigger substitution: no secret, wrong secret, ended launch', async () => {
	setup = { [KEY_A]: 'fake-setup-token-of-a-aaaaa' };
	const port = await startProxy();
	await call(port, {}); // no credential at all
	await call(port, { authorization: 'Bearer some-other-local-process' }); // its own bearer
	registered = []; // the session's launch has ended
	const r = await call(port, { authorization: CLIENT_AUTH });
	assert.equal(r.status, 401);
	assert.ok(!upstreamAuth.includes(`Bearer ${setup[KEY_A]}`), 'the setup token never left for an outside caller');
	assert.deepEqual(lookups, [], 'the Keychain is not even read for them');
});

test('accountKeyOf is claude_account.account_digest; the snapshot carries key and label together', () => {
	// Python: hashlib.sha256("u\0o\0e@x".encode()).hexdigest()[:16]
	const acct = { accountUuid: 'u', organizationUuid: 'o', emailAddress: 'e@x' };
	assert.equal(accountKeyOf(acct), '16d1dda24d773924');
	const snap = accountSnapshotOf(acct);
	assert.equal(snap?.key, '16d1dda24d773924');
	assert.match(snap?.label ?? '', /^acct_[0-9a-f]{6}$/);
	assert.equal(accountKeyOf({}), null);
	assert.equal(accountSnapshotOf(null), null);
});

test('shouldBind: a vault-only install starts; neither credential does not', () => {
	assert.equal(shouldBind(false, true), true);
	assert.equal(shouldBind(true, false), true);
	assert.equal(shouldBind(false, false), false);
});
