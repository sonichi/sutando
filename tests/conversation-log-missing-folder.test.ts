// conversation.log is written even when its logs/ folder is missing; a write that still fails says so once.
// Run: npx tsx --test --test-force-exit tests/conversation-log-missing-folder.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'convlog-nodir-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
mkdirSync(join(TMP, 'data'), { recursive: true });
mkdirSync(join(TMP, 'state'), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));

const bridge = await import('../src/task-bridge.js');
const { appendLine, resetAppendReports } = await import('../src/conversation-write-append.js');
const LOGS = join(TMP, 'logs');

describe('a missing logs folder', () => {
	it('is created by the sync and the async writers and the boundary', async () => {
		assert.equal(existsSync(LOGS), false);
		bridge.logConversation('user', 'first');
		rmSync(LOGS, { recursive: true });
		await bridge.logConversationAsync('assistant', 'second');
		rmSync(LOGS, { recursive: true });
		await bridge.logSessionBoundaryAsync('voice_goodbye');
		rmSync(LOGS, { recursive: true });
		bridge.logSessionBoundary('user_goodbye');
		assert.match(readFileSync(join(LOGS, 'conversation.log'), 'utf-8'), /\|SESSION_END\|user_goodbye\n$/);
	});

	it('a write that still fails is reported on one line, not thrown', () => {
		const blocker = join(TMP, 'blocked');
		writeFileSync(blocker, 'a file where a folder is needed');
		const seen: string[] = [];
		const orig = console.error;
		console.error = (...a: unknown[]) => { seen.push(a.join(' ')); };
		try {
			resetAppendReports();
			appendLine(join(blocker, 'logs', 'conversation.log'), 'x\n');
			appendLine(join(blocker, 'logs', 'conversation.log'), 'y\n');
		} finally { console.error = orig; }
		assert.equal(seen.length, 1);
		assert.match(seen[0], /^\[conversation-log\] append failed \(\w+\): /);
	});
});
