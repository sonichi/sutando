// Run: npx tsx --test --test-force-exit tests/closing-tools.test.ts
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, it } from 'node:test';

const workspace = mkdtempSync(join(tmpdir(), 'closing-tools-'));
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = workspace;
after(() => rmSync(workspace, { recursive: true, force: true }));

const { OUTWARD_TOOLS, CLOSING_SAFE_TOOLS, CLOSING_REFUSAL, refuseOutwardWhileClosing } = await import('../src/closing-tools.js');
const { inlineTools } = await import('../src/inline-tools.js');
const room = await import('../skills/ag2space-voice/room-read.js');
const actions = await import('../skills/ag2space-voice/room-actions.js');

const deps = { client: () => null, currentRoom: () => null, index: {}, log: () => {} } as never;
const shown = [
	...inlineTools,
	...[room.createReadRoomTool, room.createSearchRoomTool, room.createSearchCommonsTool, room.createReadPageTool, room.createWritePageTool,
		room.createAddCommentTool, room.createSendMessageTool, room.createNavigateSpaceTool, actions.createFindActionsTool,
		actions.createDescribeActionTool, actions.createRunActionTool].map((make) => make(deps)),
].map((t) => t.name);

describe('closing window: outward tools', () => {
	it('classifies every tool the voice agent shows', () => {
		const known = new Set([...OUTWARD_TOOLS, ...CLOSING_SAFE_TOOLS]);
		assert.deepEqual(shown.filter((n) => !known.has(n)), []);
	});

	it('keeps no tool in both lists, and no outward name that no tool has', () => {
		assert.deepEqual(OUTWARD_TOOLS.filter((n) => CLOSING_SAFE_TOOLS.includes(n)), []);
		assert.deepEqual(OUTWARD_TOOLS.filter((n) => !shown.includes(n)), []);
	});

	it('refuses an outward tool while closing and runs the others', async () => {
		let closing = true;
		const ran: string[] = [];
		const make = (name: string) => ({ name, execute: async () => { ran.push(name); return { ok: name }; } });
		const [call, save] = refuseOutwardWhileClosing([make('call_contact'), make('save_note')], () => closing);
		assert.deepEqual(await call.execute(), CLOSING_REFUSAL);
		assert.deepEqual(await save.execute(), { ok: 'save_note' });
		assert.deepEqual(ran, ['save_note']);
		closing = false;
		assert.deepEqual(await call.execute(), { ok: 'call_contact' });
	});

	it('is applied to the voice agent tool table from the goodbye window', () => {
		const source = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		assert.match(source, /mainAgentTools: ToolDefinition\[\] = refuseOutwardWhileClosing\(\[[^\n]*\], \(\) => goodbyeWindow\.ending\(\)\)/);
	});
});
