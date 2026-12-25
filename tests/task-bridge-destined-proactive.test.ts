import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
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
writeFileSync(join(TMP, 'tasks', 'task-w1.txt'), 'id: task-w1\nwatch_mode: observe\ntask: hi\n');
writeFileSync(join(TMP, 'tasks', 'task-o1.txt'), 'id: task-o1\ntask: hi\n');

const { startResultWatcher, aboutWatchedTask } = await import('../src/task-bridge.js');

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
		const spoken: string[] = [];
		startResultWatcher((result: string) => { spoken.push(result); }, () => true);
		assert.ok(await until(() => spoken.some(s => s.includes('Control: untagged')), 8000), `control never spoken: ${JSON.stringify(spoken)}`);
		// The voice path archives what it consumed after 10 s; wait past that.
		assert.ok(await until(() => !existsSync(join(RESULT_DIR, control)), 15000), `control not archived: ${readdirSync(RESULT_DIR).join(', ')}`);
		assert.ok(existsSync(join(RESULT_DIR, destined)), 'the destined ask is still there for its bridge to claim');
		assert.ok(spoken.some(s => s.includes('an ordinary task')), 'a message about an ordinary task is spoken');
		assert.ok(existsSync(join(RESULT_DIR, WATCHED)) && !spoken.some(s => s.includes('only read')), 'one about a watched message is left alone');
		assert.ok(!spoken.some(s => s.includes('ship it?')), `voice spoke the destined ask: ${JSON.stringify(spoken)}`);
	});

	it('holds a file while nobody can say whether its task was only read, and asks again', () => {
		const file = 'proactive-about-task-w2--1.txt';
		const fails = () => { throw new Error('no python'); };
		assert.equal(aboutWatchedTask(file, 1000, fails), true);
		assert.equal(aboutWatchedTask(file, 2000, () => 'no'), true, 'not asked again at once');
		assert.equal(aboutWatchedTask(file, 100_000), false, 'asked again');
		assert.equal(aboutWatchedTask(file, 200_000, fails), false, 'an answer is kept');
		assert.equal(aboutWatchedTask('proactive-note.txt'), false, 'names no task: nobody is asked');
	});
});
