/** press_key with a named app: if the switch fails, no key is pressed. A stand-in osascript records the calls. */

import { after, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const dir = mkdtempSync(join(tmpdir(), 'press-key-'));
const calls = join(dir, 'calls');
writeFileSync(join(dir, 'osascript'), `#!/bin/sh\necho "$2" >> '${calls}'\ncase "$2" in *activate*) echo "execution error: Can't get application. (-1728)" >&2; exit 1;; esac\n`);
chmodSync(join(dir, 'osascript'), 0o755);
const previousEnv = { ...process.env };
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = dir;
const { pressKeyTool } = await import('../src/inline-tools.js');
after(() => {
	process.env = previousEnv;
	rmSync(dir, { recursive: true, force: true });
});

describe('press_key with an app that cannot be switched to', { skip: process.platform !== 'darwin' }, () => {
	for (const key of ['enter', 'j']) {
		it(`presses nothing and reports the failed switch (${key})`, async () => {
			rmSync(calls, { force: true });
			process.env.PATH = dir; // only the stand-in: no real keystroke can be sent
			const r = await pressKeyTool.execute({ key, app: 'Nope' }, {} as never) as { status?: string; error?: string };
			assert.equal(r.status, undefined);
			assert.match(r.error ?? '', /could not switch to Nope, so no key was pressed/);
			assert.ok(existsSync(calls), 'the stand-in ran');
			assert.equal(readFileSync(calls, 'utf-8'), 'tell application "Nope" to activate\n');
		});
	}
});
