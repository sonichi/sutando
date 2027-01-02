/**
 * "Copy logs" reads the voice log through the web client's own /api/voice-log: the owner's page gets
 * it with the configured bearer added; a page under a DNS-rebinding Host, and a device on the network
 * without LAN sharing, do not, and the agent API is never asked for them.
 *
 * web-client.ts starts a server on import, so the handler's own source runs here against a stub API.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createServer, request, type RequestListener } from 'node:http';
import type { AddressInfo } from 'node:net';
import { test } from 'node:test';
import ts from 'typescript';
import { rebindingSafeHost } from '../src/rebinding-safe-host.js';

const SOURCE = readFileSync(new URL('../src/web-client.ts', import.meta.url), 'utf8');
const BLOCK = SOURCE.slice(SOURCE.indexOf('// Task history carries owner prompts'), SOURCE.indexOf('if (url.pathname === BROWSER_TRANSPORT_ROUTE)'));

async function listen(handler: RequestListener) {
	const server = createServer(handler);
	await new Promise<void>(done => server.listen(0, '127.0.0.1', done));
	return { port: (server.address() as AddressInfo).port, close: () => { server.close(); server.closeAllConnections(); } };
}

async function ask({ path = '/api/voice-log', host = 'localhost:8080', method = 'GET', loopback = true, lanShare = false, allowed = '' } = {}) {
	const asked: unknown[] = [];
	const api = await listen((req, res) => { asked.push([req.method, req.url, req.headers.authorization, req.headers.origin]); res.end('{"lines":["said"]}'); });
	assert.equal(BLOCK.split('port: 7843').length, 2);
	const js = ts.transpile(`function handle(req, res, url) {${BLOCK.replace('port: 7843', `port: ${api.port}`)} res.writeHead(404); res.end(); }`);
	const handle = new Function('LAN_SHARE', 'isLoopbackAddress', 'httpRequest', 'process', 'rebindingSafeHost', `${js}; return handle;`)(
		lanShare, () => loopback, request, { env: { SUTANDO_API_TOKEN: 'made-up', AGENT_API_ALLOWED_HOSTS: allowed } }, rebindingSafeHost);
	const web = await listen((req, res) => handle(req, res, new URL(req.url || '/', `http://${req.headers.host}`)));
	try {
		return await new Promise<{ status?: number; body: string; asked: unknown[] }>((done, fail) => {
			request({ host: '127.0.0.1', port: web.port, path, method, headers: { Host: host, Origin: `http://${host}` } }, res => {
				let body = '';
				res.on('data', chunk => { body += chunk; }).on('end', () => done({ status: res.statusCode, body, asked }));
			}).on('error', fail).end();
		});
	} finally { api.close(); web.close(); }
}

test('the owner\'s page reads the log, with the bearer added and no Origin passed on', async () => {
	for (const options of [{}, { host: '127.0.0.1:8080' }, { host: '[::1]:8080' }, { host: 'my-mac.lan:8080', allowed: 'other.lan, My-Mac.lan' }, { host: '192.168.1.20:8080', loopback: false, lanShare: true }]) {
		const { status, body, asked } = await ask(options);
		assert.deepEqual([status, body, asked], [200, '{"lines":["said"]}', [['GET', '/logs/voice', 'Bearer made-up', undefined]]], JSON.stringify(options));
	}
});

test('a rebinding Host, a network device without LAN sharing and another method are refused', async () => {
	for (const [options, want] of [[{ host: 'evil.example:8080' }, 403], [{ host: 'localhost.evil.example' }, 403], [{ host: 'evil.example', loopback: false, lanShare: true }, 403],
		[{ host: '192.168.1.20:8080', loopback: false }, 403], [{ method: 'POST' }, 405]] as const) {
		const { status, asked } = await ask(options);
		assert.deepEqual([status, asked], [want, []], JSON.stringify(options));
	}
});

test('the two history routes still reach their own agent API paths', async () => {
	assert.deepEqual((await ask({ path: '/api/task-history' })).asked, [['GET', '/tasks/history', 'Bearer made-up', undefined]]);
	assert.deepEqual((await ask({ path: '/api/task-workstreams/infer', method: 'POST' })).asked, [['POST', '/tasks/workstreams/infer', 'Bearer made-up', undefined]]);
});
