import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { createHash } from 'node:crypto';
import { join } from 'node:path';

// Cross-consumer window: with a voice client connected, the result watcher must
// leave a `.to-<bridge>` proactive file for that bridge's drain — never speak it,
// never archive it — while an untagged proactive file is still spoken and archived.
const TMP = mkdtempSync(join(tmpdir(), 'sutando-destined-proactive-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
const RESULT_DIR = join(TMP, 'results');
mkdirSync(RESULT_DIR, { recursive: true });
mkdirSync(join(TMP, 'tasks'), { recursive: true });
const WATCHED = 'proactive-about-task-w1--1800000000002.txt';
const ORDINARY = 'proactive-about-task-o1--1800000000003.txt';
// A watched message's own result, and owner notices whose routing is gone or damaged: held like the first.
const HELD = ['task-w1.txt', 'task-marked.txt', 'proactive-owner-notice-watched-0123-b0123456789abcdef.txt',
	'proactive-owner-notice-watched-0123.txt', 'proactive-owner-notice-watched-0123-b0123456789abcdef.to-.txt'];
mkdirSync(join(TMP, 'state', 'watched-tasks'), { recursive: true });
writeFileSync(join(TMP, 'state', 'watched-tasks', `watched-${createHash('sha256').update('task-marked').digest('hex').slice(0, 24)}`), '{}');
writeFileSync(join(TMP, 'tasks', 'task-w1.txt'), 'id: task-w1\nwatch_mode: observe\ntask: hi\n');
writeFileSync(join(TMP, 'tasks', 'task-o1.txt'), 'id: task-o1\ntask: hi\n');

const { startResultWatcher, setTaskStatusCallback, withheldFromVoice } = await import('../src/task-bridge.js');

const until = async (cond: () => boolean, ms: number) => {
	const end = Date.now() + ms;
	while (Date.now() < end) {
		if (cond()) return true;
		await new Promise(r => setTimeout(r, 100));
	}
	return cond();
};

describe('result watcher vs a bridge-destined proactive file', () => {
	it('speaks and archives the untagged control, leaves the .to-ag2space ask in place, unspoken', async () => {
		const destined = 'proactive-ask-1800000000000-7-abcdef.to-ag2space.txt';
		const control = 'proactive-ask-1800000000001-7-abcdef.txt';
		writeFileSync(join(RESULT_DIR, destined), '[channel: !room:ag2.space]\nQuestion for you: ship it?\n');
		writeFileSync(join(RESULT_DIR, control), '[dm-only]\nControl: untagged proactive.\n');
		writeFileSync(join(RESULT_DIR, WATCHED), 'About a message that was only read.\n');
		writeFileSync(join(RESULT_DIR, ORDINARY), 'About an ordinary task.\n');
		for (const file of HELD) writeFileSync(join(RESULT_DIR, file), 'Held words, not for voice.\n');
		writeFileSync(join(RESULT_DIR, 'task-o1.txt'), 'The result of an ordinary task.\n');
		const spoken: string[] = [];
		const logged: string[] = [];
		const log = console.log;
		console.log = (...args: unknown[]) => { logged.push(args.join(' ')); log(...args); };
		const status: string[] = [];
		setTaskStatusCallback((id, _s, text) => { status.push(`${id} ${text}`); });
		startResultWatcher((result: string) => { spoken.push(result); }, () => true);
		assert.ok(await until(() => spoken.some(s => s.includes('Control: untagged')), 8000), `control never spoken: ${JSON.stringify(spoken)}`);
		// The voice path archives what it consumed after 10 s; wait past that.
		assert.ok(await until(() => !existsSync(join(RESULT_DIR, control)), 15000), `control not archived: ${readdirSync(RESULT_DIR).join(', ')}`);
		assert.ok(existsSync(join(RESULT_DIR, destined)), 'the destined ask is still there for its bridge to claim');
		assert.ok(spoken.some(s => s.includes('an ordinary task')), 'a message about an ordinary task is spoken');
		assert.ok(existsSync(join(RESULT_DIR, WATCHED)) && !spoken.some(s => s.includes('only read')), 'one about a watched message is left alone');
		assert.ok(spoken.some(s => s.includes('result of an ordinary task')), 'the result of an ordinary task is spoken');
		console.log = log;
		for (const file of HELD) assert.ok(existsSync(join(RESULT_DIR, file)), `${file} is left alone`);
		assert.ok(![...spoken, ...logged, ...status].some(s => s.includes('Held words') || s.includes('task-w1') || s.includes('task-marked')),
			'and nothing of it is spoken, logged or shown');
		assert.ok(!spoken.some(s => s.includes('ship it?')), `voice spoke the destined ask: ${JSON.stringify(spoken)}`);
	});

	it('holds what is not checked yet, and only voice\'s own tasks go on when nobody can be asked', () => {
		writeFileSync(join(TMP, 'tasks', 'task-v1.txt'), 'id: task-v1\nsource: voice\ntask: hi\n');
		const files = ['task-v1.txt', 'proactive-result-task-v1-1700.txt', 'task-x1.txt', 'proactive-note.txt', 'voice-1.txt'];
		let answer: (said: string[] | null) => void = () => {};
		const asked: string[][] = [];
		const held = (now: number) => [...withheldFromVoice(files, () => {}, now, (names, done) => { asked.push(names); answer = done; })];
		const results = files.slice(0, 4);
		assert.deepEqual(held(1000), results, 'voice-* is voice\'s own channel');
		assert.deepEqual(held(1000), results);
		assert.deepEqual(asked, [results], 'asked once for all, in one go');
		answer(null);
		assert.deepEqual(held(2000), ['task-x1.txt', 'proactive-note.txt']);
		assert.equal(asked.length, 1, 'not asked again at once');
		held(100_000);
		answer(['no', 'no', 'unknown', 'no']);
		assert.deepEqual(held(100_001), ['task-x1.txt'], 'what cannot be told is held');
		held(200_000);
		assert.deepEqual(asked.at(-1), ['task-x1.txt'], 'and asked again; an answer is kept');
		answer(['yes']);
		assert.deepEqual(held(900_000), ['task-x1.txt']);
		assert.equal(asked.length, 3);
	});
});
