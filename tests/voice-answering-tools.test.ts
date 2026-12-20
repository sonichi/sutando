/** Which voice tools answer a turn themselves: each screen action is a real inline tool, and looking or a status call is not one. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { SCREEN_ACTION_TOOLS, answeringToolNames } from '../src/voice-answering-tools.js';

const src = (f: string) => readFileSync(join(import.meta.dirname ?? '.', '..', 'src', f), 'utf-8');

describe('answering tools', () => {
	it('every screen action names an inline tool on the owner\'s table', () => {
		const declared = src('inline-tools.ts') + src('browser-tools.ts');
		const owner = /export const ownerOnlyTools = forHostPlatform\(\[([\s\S]*?)\]\);/.exec(src('inline-tools.ts'))?.[1] ?? '';
		for (const name of SCREEN_ACTION_TOOLS) {
			assert.match(declared, new RegExp(`name: '${name}',`), `${name} is declared`);
			const id = name.replace(/_(\w)/g, (_m, c: string) => c.toUpperCase()) + 'Tool';
			assert.match(owner, new RegExp(`\\b${id}\\b`), `${name} is owner-only`);
		}
	});

	it('merges the skills\' tools with cancel_task and the screen actions', () => {
		const set = answeringToolNames(['read_room', 'focus_window']);
		for (const n of ['read_room', 'focus_window', 'cancel_task', 'switch_app', 'type_text', 'scroll']) assert.ok(set.has(n), n);
	});

	it('leaves looking, status and work to the turn check', () => {
		const set = answeringToolNames([]);
		for (const n of ['describe_screen', 'capture_screen', 'get_task_status', 'get_core_status', 'work']) assert.ok(!set.has(n), n);
	});
});
